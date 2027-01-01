"""A made-up phone and a made-up push service for the reminder tests (Phase 5 Task 5).

`Device` holds a test subscription's private keys, as a browser would, so a test can decrypt
what Clear sent. `PushStub` is an httpx MockTransport standing in for the push hosts: no test
reaches a real push service. It checks the VAPID token (ES256, aud, exp within 24 h, sub),
decrypts each payload and answers as told.
"""

import base64
import json
import os
import sqlite3
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import http_ece
import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from clear.db import write_tx


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass
class Device:
    endpoint: str = "https://web.push.apple.com/made-up-device-token-7702"
    key: ec.EllipticCurvePrivateKey = field(
        default_factory=lambda: ec.generate_private_key(ec.SECP256R1())
    )
    auth: bytes = field(default_factory=lambda: os.urandom(16))

    @property
    def p256dh(self) -> str:
        return b64(
            self.key.public_key().public_bytes(
                serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
            )
        )

    def subscription(self) -> dict[str, Any]:
        return {"endpoint": self.endpoint, "keys": {"p256dh": self.p256dh, "auth": b64(self.auth)}}

    def decrypt(self, body: bytes) -> bytes:
        out: bytes = http_ece.decrypt(
            body, private_key=self.key, auth_secret=self.auth, version="aes128gcm"
        )
        return out


def add_device(ops: sqlite3.Connection, device: Device) -> str:
    sid = str(uuid.uuid7())
    with write_tx(ops):
        ops.execute(
            "INSERT INTO push_subscription (id, endpoint, p256dh, auth, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (sid, device.endpoint, device.p256dh, b64(device.auth), "2027-01-01T00:00:00.000000Z"),
        )
    return sid


def verify_jwt(header: str, now: datetime, endpoint: str) -> dict[str, Any]:
    """The Authorization header's claims, once its signature and claims are checked."""
    assert header.startswith("vapid t=")
    t_part, k_part = header[len("vapid ") :].split(", ")
    jwt, public = t_part[2:], k_part[2:]
    head, body, sig = jwt.split(".")
    assert json.loads(b64d(head))["alg"] == "ES256"
    raw = b64d(sig)
    der = encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:]))
    key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b64d(public))
    key.verify(der, f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))
    claims: dict[str, Any] = json.loads(b64d(body))
    url = httpx.URL(endpoint)
    assert claims["aud"] == f"{url.scheme}://{url.host}"
    assert now.timestamp() < claims["exp"] <= (now + timedelta(hours=24)).timestamp()
    assert claims["sub"].startswith(("mailto:", "https://"))
    return claims


@dataclass
class Received:
    endpoint: str
    headers: dict[str, str]
    payload: dict[str, str]


@dataclass
class PushStub:
    """Answers each request with the next of `answers` (status, headers), then `default`."""

    devices: dict[str, Device] = field(default_factory=dict)
    answers: list[tuple[int, dict[str, str]]] = field(default_factory=list)
    default: int = 201
    now: datetime | None = None  # the moment the test sends at; the real clock if None
    received: list[Received] = field(default_factory=list)
    calls: int = 0

    def add(self, device: Device) -> Device:
        self.devices[device.endpoint] = device
        return device

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        endpoint = str(request.url)
        device = self.devices[endpoint]
        verify_jwt(request.headers["authorization"], self.now or datetime.now(UTC), endpoint)
        assert request.headers["content-encoding"] == "aes128gcm"
        payload = json.loads(device.decrypt(request.content))
        self.received.append(Received(endpoint, dict(request.headers), payload))
        status, headers = self.answers.pop(0) if self.answers else (self.default, {})
        return httpx.Response(status, headers=headers, text="made-up push service reply")

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def payloads(self) -> Iterator[dict[str, str]]:
        return (r.payload for r in self.received)
