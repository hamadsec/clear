"""One Web Push message to one phone (RFC 8030, RFC 8291, RFC 8292): encrypted, signed, sent.

Clear sends only to the big push services' own hosts, over https on port 443 (Review Focus 5):
a subscription pointing anywhere else is refused when it is made and again when it is used. The
payload is encrypted with the phone's keys (`aes128gcm`, a fresh salt and sender key each
time), so the push service carries it without reading it. Neither the endpoint nor the push
service's answer is ever logged: an endpoint is as good as an address for that phone.
"""

import base64
import binascii
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

import http_ece
import httpx
from cryptography.hazmat.primitives.asymmetric import ec

from clear.db import write_tx
from clear.remind import vapid

PUSH_HOSTS = (
    "push.apple.com",
    "fcm.googleapis.com",
    "updates.push.services.mozilla.com",
    "notify.windows.com",
)  # suffix match on a dot boundary; https, port 443 only
PAYLOAD_MAX = 3_000  # bytes before encryption (Apple refuses over 4 KB)
TTL_S = 43_200  # Apple refuses a missing or zero TTL; half a day, then the message is dropped
URGENCY = "normal"
TOPIC = "clear-daily"  # Topic: <= 32 base64url characters; a newer daily replaces an unread one
ENDPOINT_MAX = 2_048
TIMEOUT_S = 30.0

# The one sender of push messages: only this module (and interpret/openrouter.py, for the AI
# provider) imports httpx (test_only_openrouter_module_imports_httpx).
Client = httpx.Client
Transport = httpx.BaseTransport


def new_client(transport: Transport | None = None) -> Client:
    """The worker's client for push services: no redirects followed. `transport` for tests."""
    return httpx.Client(transport=transport, follow_redirects=False)


def endpoint_allowed(url: str, *, plain_http_hosts: frozenset[str] = frozenset()) -> bool:
    """Whether Clear may send to `url`: https on port 443 to one of PUSH_HOSTS or a name under
    one, with no user name and no fragment; plain http only to a host in `plain_http_hosts`
    (the stack tests' stub, when the config allows it)."""
    if not url or len(url) > ENDPOINT_MAX or any(c.isspace() or ord(c) < 0x20 for c in url):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return False
    if "@" in parts.netloc or parts.username is not None or parts.fragment:
        return False
    if parts.scheme == "http" and host in plain_http_hosts:
        return True
    if parts.scheme != "https" or port not in (None, 443):
        return False
    return any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def keys_valid(p256dh: str, auth: str) -> bool:
    """A phone's keys as a browser gives them: a P-256 point (65 bytes, uncompressed) and a
    16-byte auth secret, both base64url."""
    try:
        point, secret = _b64d(p256dh), _b64d(auth)
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    except ValueError, binascii.Error:
        return False
    return len(point) == 65 and point[0] == 4 and len(secret) == 16


def subscribe(
    ops: sqlite3.Connection, endpoint: str, p256dh: str, auth: str, now: datetime
) -> None:
    """Keep a phone's subscription; the same endpoint again replaces its keys (upsert)."""
    with write_tx(ops):
        ops.execute(
            "INSERT INTO push_subscription (id, endpoint, p256dh, auth, created_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (endpoint) DO UPDATE SET "
            "p256dh = excluded.p256dh, auth = excluded.auth, last_status = NULL, failures = 0",
            (
                str(uuid.uuid7()),
                endpoint,
                p256dh,
                auth,
                now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            ),
        )


def unsubscribe(ops: sqlite3.Connection, endpoint: str) -> None:
    """This phone stops: its subscription is deleted."""
    with write_tx(ops):
        ops.execute("DELETE FROM push_subscription WHERE endpoint = ?", (endpoint,))


def encrypt(payload: bytes, p256dh: str, auth: str) -> bytes:
    """`payload` encrypted for the phone whose keys are `p256dh` and `auth` (base64url), as
    RFC 8291 says: a new sender key and a fresh 16-byte salt for every message."""
    out: bytes = http_ece.encrypt(
        payload,
        salt=os.urandom(16),
        private_key=ec.generate_private_key(ec.SECP256R1()),
        dh=_b64d(p256dh),
        auth_secret=_b64d(auth),
        version="aes128gcm",
    )
    return out


@dataclass(frozen=True)
class Sent:
    status: int  # 0 when the push service could not be reached
    gone: bool  # 404 or 410: the subscription is over; drop it
    retry: bool  # 429, 5xx or no answer: worth another try within the day's window
    retry_after: float | None = None  # seconds, from a Retry-After header in seconds


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after", "").strip()
    return float(value) if value.isdigit() else None


def send(
    client: httpx.Client,
    sub: sqlite3.Row,
    payload: bytes,
    key: ec.EllipticCurvePrivateKey,
    contact: str,
    now: datetime,
    *,
    topic: str | None,
    plain_http_hosts: frozenset[str] = frozenset(),
) -> Sent:
    """Send `payload` to one subscription. Raises ValueError, sending nothing, for an endpoint
    off the list or a payload over PAYLOAD_MAX."""
    endpoint = str(sub["endpoint"])
    if not endpoint_allowed(endpoint, plain_http_hosts=plain_http_hosts):
        raise ValueError("this push service is not one Clear sends to")
    if len(payload) > PAYLOAD_MAX:
        raise ValueError("the message is longer than a push service takes")
    body = encrypt(payload, str(sub["p256dh"]), str(sub["auth"]))
    headers = {
        "TTL": str(TTL_S),
        "Urgency": URGENCY,
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "Authorization": (
            f"vapid t={vapid.token(key, endpoint, contact, now)}, k={vapid.public_key_b64(key)}"
        ),
    }
    if topic is not None:
        headers["Topic"] = topic
    try:
        response = client.post(
            endpoint, content=body, headers=headers, timeout=TIMEOUT_S, follow_redirects=False
        )
    except httpx.HTTPError:
        return Sent(status=0, gone=False, retry=True)
    status = response.status_code
    if 200 <= status < 300:
        return Sent(status=status, gone=False, retry=False)
    if status in (404, 410):
        return Sent(status=status, gone=True, retry=False)
    if status == 429 or status >= 500:
        return Sent(status=status, gone=False, retry=True, retry_after=_retry_after(response))
    return Sent(status=status, gone=False, retry=False)
