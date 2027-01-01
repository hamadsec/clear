"""The VAPID key and its token (RFC 8292): how a push service knows the message is Clear's.

The key is a P-256 private key in PEM, the worker's Docker secret `push_key`; an empty or
missing file means reminders are off. The key is never displayed, printed, logged or stored
in a database: only its public half leaves the worker (ops setting `push.public_key`). Made
with `python -m clear push new-key`, whose output goes straight into the secret file.
"""

import base64
import json
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

KEY_FILE = "push_key"  # Docker secret; PEM, P-256; empty file = reminders off
TOKEN_HOURS = 12  # RFC 8292: exp at most 24 h ahead; one token per send (Apple: at most hourly)


class BadKey(Exception):
    """The key file holds something other than a P-256 private key. The message never repeats
    the file's contents."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def load_key(secrets: Path) -> ec.EllipticCurvePrivateKey | None:
    """The push key in `secrets/push_key`; None when the file is missing or empty."""
    try:
        raw = (secrets / KEY_FILE).read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise BadKey(f"the push key file cannot be read ({type(e).__name__})") from None
    if not raw.strip():
        return None
    try:
        key = serialization.load_pem_private_key(raw, password=None)
    except Exception:
        raise BadKey("the push key file does not hold a PEM private key") from None
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise BadKey("the push key is not a P-256 key; make one with `push new-key`")
    return key


def public_key_b64(key: ec.EllipticCurvePrivateKey) -> str:
    """The public key as a browser's `applicationServerKey` wants it: the uncompressed point,
    base64url without padding."""
    point = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return _b64(point)


def audience(endpoint: str) -> str:
    """The push service's origin: scheme and host, and the port only when it is not the
    scheme's default."""
    url = urlsplit(endpoint)
    host = url.hostname or ""
    port = url.port
    default = {"https": 443, "http": 80}.get(url.scheme)
    return f"{url.scheme}://{host}" + (f":{port}" if port and port != default else "")


def token(key: ec.EllipticCurvePrivateKey, endpoint: str, contact: str, now: datetime) -> str:
    """An ES256 JWT: aud the endpoint's origin, exp now + 12 h, sub the contact."""
    if not contact.startswith(("mailto:", "https://")):
        raise ValueError("the VAPID contact must be a mailto: or https:// address")
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    header = _b64(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = {
        "aud": audience(endpoint),
        "exp": int((now + timedelta(hours=TOKEN_HOURS)).timestamp()),
        "sub": contact,
    }
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{body}".encode("ascii")
    r, s = decode_dss_signature(key.sign(signing_input, ec.ECDSA(hashes.SHA256())))
    signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")  # JOSE form, not DER
    return f"{header}.{body}.{_b64(signature)}"


def new_key_pem() -> bytes:
    """A fresh P-256 private key in PEM (PKCS #8, unencrypted: the file is the secret)."""
    return ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
