"""Sending one Web Push message (Phase 5 Task 5): the allowlist, encryption and the answers a
push service gives. The push hosts are a MockTransport; no test reaches a real push service."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from clear.db import open_db
from clear.migrate import migrate
from clear.remind import push, vapid
from clear.stores import Store
from tests.unit.remind_helpers import Device, PushStub, add_device, verify_jwt

NOW = datetime(2027, 1, 5, 8, 0, tzinfo=UTC)
CONTACT = "https://github.com/hamadsec/clear"
PAYLOAD = json.dumps({"title": "Clear", "body": "made-up line", "url": "/#/today"}).encode()


@pytest.fixture
def ops(tmp_path: Path) -> sqlite3.Connection:
    conn = open_db(tmp_path / "ops.db")
    migrate(conn, Store.OPS)
    return conn


def _sub(ops: sqlite3.Connection, device: Device) -> sqlite3.Row:
    sid = add_device(ops, device)
    row: sqlite3.Row = ops.execute(
        "SELECT * FROM push_subscription WHERE id = ?", (sid,)
    ).fetchone()
    return row


def test_encrypt_round_trips_with_a_test_subscription() -> None:
    device = Device()
    auth = device.subscription()["keys"]["auth"]
    one = push.encrypt(PAYLOAD, device.p256dh, auth)
    two = push.encrypt(PAYLOAD, device.p256dh, auth)
    assert device.decrypt(one) == PAYLOAD == device.decrypt(two)
    assert one[:16] != two[:16]  # a fresh salt for every message
    assert PAYLOAD not in one


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://web.push.apple.com/abc", True),
        ("https://fcm.googleapis.com/fcm/send/abc", True),
        ("https://updates.push.services.mozilla.com/wpush/v2/abc", True),
        ("https://wns2-db5p.notify.windows.com/w/?token=abc", True),
        ("https://web.push.apple.com:443/abc", True),
        ("http://web.push.apple.com/abc", False),
        ("https://web.push.apple.com:8443/abc", False),
        ("https://10.0.0.1/abc", False),
        ("https://[::1]/abc", False),
        ("https://localhost/abc", False),
        ("https://fcm.googleapis.com.evil.example/abc", False),
        ("https://evilfcm.googleapis.com.example/abc", False),
        ("https://notpush.apple.com/abc", False),
        ("https://user:pw@web.push.apple.com/abc", False),
        ("https://user@web.push.apple.com/abc", False),
        ("https://web.push.apple.com./abc", False),
        ("https://web.push.apple.com/abc#frag", False),
        ("ftp://web.push.apple.com/abc", False),
        ("not a url", False),
        ("https://web.push.apple.com/a b", False),
        ("https://web.push.apple.com/" + "a" * 2100, False),
        ("http://push-stub:8090/push/abc", False),  # the stub only when the test allows it
    ],
)
def test_review_focus_5_endpoint_allowlist(url: str, ok: bool) -> None:
    assert push.endpoint_allowed(url) is ok


def test_the_test_host_is_allowed_only_when_named() -> None:
    hosts = frozenset({"push-stub"})
    assert push.endpoint_allowed("http://push-stub:8090/push/abc", plain_http_hosts=hosts)
    assert not push.endpoint_allowed("http://other-stub:8090/push/abc", plain_http_hosts=hosts)
    assert not push.endpoint_allowed("http://user@push-stub:8090/p", plain_http_hosts=hosts)


def test_send_carries_the_headers_a_push_service_needs(ops: sqlite3.Connection) -> None:
    stub = PushStub(now=NOW)
    device = stub.add(Device())
    key = ec.generate_private_key(ec.SECP256R1())
    with stub.client() as client:
        sent = push.send(client, _sub(ops, device), PAYLOAD, key, CONTACT, NOW, topic=push.TOPIC)
    assert sent == push.Sent(status=201, gone=False, retry=False)
    (got,) = stub.received
    assert got.payload == json.loads(PAYLOAD)
    h = got.headers
    assert h["ttl"] == "43200" and int(h["ttl"]) > 0  # Apple refuses a missing or zero TTL
    assert h["urgency"] == "normal"
    assert h["topic"] == "clear-daily" and len(h["topic"]) <= 32
    assert h["content-encoding"] == "aes128gcm"
    assert f"k={vapid.public_key_b64(key)}" in h["authorization"]
    claims = verify_jwt(h["authorization"], NOW, device.endpoint)
    assert claims["sub"] == CONTACT


def test_send_without_a_topic_has_no_topic_header(ops: sqlite3.Connection) -> None:
    stub = PushStub(now=NOW)
    device = stub.add(Device())
    key = ec.generate_private_key(ec.SECP256R1())
    with stub.client() as client:
        push.send(client, _sub(ops, device), PAYLOAD, key, CONTACT, NOW, topic=None)
    assert "topic" not in stub.received[0].headers


@pytest.mark.parametrize(
    ("status", "headers", "gone", "retry", "after"),
    [
        (201, {}, False, False, None),
        (404, {}, True, False, None),
        (410, {}, True, False, None),
        (429, {"Retry-After": "120"}, False, True, 120.0),
        (429, {"Retry-After": "soon"}, False, True, None),
        (503, {}, False, True, None),
        (400, {}, False, False, None),
        (403, {}, False, False, None),
        (413, {}, False, False, None),
    ],
)
def test_send_reads_the_answer(
    ops: sqlite3.Connection,
    status: int,
    headers: dict[str, str],
    gone: bool,
    retry: bool,
    after: float | None,
) -> None:
    stub = PushStub(now=NOW, answers=[(status, headers)])
    device = stub.add(Device())
    key = ec.generate_private_key(ec.SECP256R1())
    with stub.client() as client:
        sent = push.send(client, _sub(ops, device), PAYLOAD, key, CONTACT, NOW, topic=None)
    assert (sent.status, sent.gone, sent.retry, sent.retry_after) == (status, gone, retry, after)


def test_a_network_failure_is_retryable_and_names_no_endpoint(ops: sqlite3.Connection) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("made-up failure", request=request)

    key = ec.generate_private_key(ec.SECP256R1())
    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        sent = push.send(client, _sub(ops, Device()), PAYLOAD, key, CONTACT, NOW, topic=None)
    assert sent == push.Sent(status=0, gone=False, retry=True)


def test_send_refuses_an_endpoint_off_the_list_and_a_large_payload(
    ops: sqlite3.Connection,
) -> None:
    stub = PushStub(now=NOW)
    key = ec.generate_private_key(ec.SECP256R1())
    inside = stub.add(Device(endpoint="https://10.0.0.1/made-up"))
    with stub.client() as client:
        with pytest.raises(ValueError):
            push.send(client, _sub(ops, inside), PAYLOAD, key, CONTACT, NOW, topic=None)
        ok = stub.add(Device())
        with pytest.raises(ValueError):
            big = b"x" * (push.PAYLOAD_MAX + 1)
            push.send(client, _sub(ops, ok), big, key, CONTACT, NOW, topic=None)
    assert stub.calls == 0
