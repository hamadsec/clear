"""A made-up Web Push service for the stack tests (Phase 5 Task 5).

Run in the engine image by tests/stack/compose.push.yaml, with this file bind-mounted read-only;
it needs only the standard library and the engine's own `cryptography` and `http_ece`. It
plays one phone: at start it makes a throwaway subscription key pair and writes the public half
to $STUB_DIR/subscription.json, for the test to hand to Clear as a phone would. Plain http at
host `push-stub`, which Clear sends to only when `[push] allow_test_host = true`.

For each POST it checks the VAPID token (ES256 signature against the `k=` key, `aud` this
service's origin, `exp` within 24 hours, `sub` a mailto: or https: contact), decrypts the
payload with the subscription's private keys, and appends to $STUB_DIR/pushes.jsonl the path,
the headers, the token's claims and the decrypted payload. It answers 201, or the status in
$STUB_DIR/answer.json ({"status": 410}) if that file exists. GET /health is the healthcheck.
No real phone, key or push service is involved.
"""

import base64
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import http_ece
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

DIR = Path(os.environ.get("STUB_DIR", "/push-data"))
ORIGIN = "http://push-stub:8090"
ENDPOINT = f"{ORIGIN}/push/made-up-device-7702"
LOCK = threading.Lock()
KEY = ec.generate_private_key(ec.SECP256R1())
AUTH = os.urandom(16)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def check_token(header: str) -> tuple[bool, dict, str]:
    """(valid, claims, why not) of an `Authorization: vapid t=..., k=...` header."""
    try:
        scheme, _, rest = header.partition(" ")
        parts = dict(p.strip().split("=", 1) for p in rest.split(","))
        head, body, sig = parts["t"].split(".")
        if scheme != "vapid" or json.loads(b64d(head)).get("alg") != "ES256":
            return False, {}, "not a vapid ES256 token"
        raw = b64d(sig)
        der = encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:]))
        public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b64d(parts["k"]))
        public.verify(der, f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))
        claims = json.loads(b64d(body))
    except Exception as e:
        return False, {}, f"unreadable or badly signed ({type(e).__name__})"
    if claims.get("aud") != ORIGIN:
        return False, claims, "aud is not this service's origin"
    if not time.time() < claims.get("exp", 0) <= time.time() + 24 * 3600:
        return False, claims, "exp is not within 24 hours"
    if not str(claims.get("sub", "")).startswith(("mailto:", "https:")):
        return False, claims, "sub is not a mailto: or https: contact"
    return True, claims, ""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send(200 if self.path == "/health" else 404)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        ok, claims, why = check_token(self.headers.get("Authorization", ""))
        try:
            payload = json.loads(
                http_ece.decrypt(raw, private_key=KEY, auth_secret=AUTH, version="aes128gcm")
            )
        except Exception as e:
            payload = {"undecryptable": type(e).__name__}
        line = {
            "path": self.path,
            "headers": dict(self.headers.items()),
            "token_ok": ok,
            "token_problem": why,
            "claims": claims,
            "payload": payload,
            "bytes": len(raw),
        }
        with LOCK, (DIR / "pushes.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
        try:
            status = int(json.loads((DIR / "answer.json").read_text("utf-8"))["status"])
        except OSError, ValueError, KeyError:
            status = 201
        self.send(status if self.path.startswith("/push/") else 404)

    def send(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:  # quiet: the record file is the log
        pass


if __name__ == "__main__":
    public = KEY.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    sub = {"endpoint": ENDPOINT, "keys": {"p256dh": b64(public), "auth": b64(AUTH)}}
    (DIR / "subscription.json").write_text(json.dumps(sub), encoding="utf-8")
    ThreadingHTTPServer(("0.0.0.0", 8090), Handler).serve_forever()  # noqa: S104 - its own network
