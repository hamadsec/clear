"""The phone reminder through contract v1 (Phase 5 Task 5): the public key, a phone's
subscription, the test message, and reminders off. The api never sends: the worker does, and
here its daily run is called with the app's own stores and a made-up push service. Every text
and key here is made up (FR-21.10).
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from clear.db import write_tx
from clear.remind import daily
from tests.acceptance.conftest import Seed
from tests.acceptance.test_actions import NOTICE, bill
from tests.unit.remind_helpers import Device, PushStub

APPLE = Device()
AT_EIGHT = datetime(2027, 1, 5, 8, 0, 30, tzinfo=UTC)


def _public_key(seed: Seed, value: str = "made-up-public-key") -> None:
    with write_tx(seed.g.ops):
        seed.g.ops.execute(
            "INSERT INTO setting (key, value) VALUES ('push.public_key', ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (json.dumps(value),),
        )


def _subs(seed: Seed) -> list[dict[str, Any]]:
    return [dict(r) for r in seed.g.ops.execute("SELECT * FROM push_subscription")]


def test_push_key_is_what_the_worker_wrote(client: TestClient, seed: Seed) -> None:
    assert client.get("/v1/push/key").json() == {"public_key": None}
    _public_key(seed)
    assert client.get("/v1/push/key").json() == {"public_key": "made-up-public-key"}


def test_a_phone_subscribes_once_and_stops(
    client: TestClient, seed: Seed, audit_rows: Callable[[], list[dict[str, Any]]]
) -> None:
    r = client.post("/v1/push/subscriptions", json=APPLE.subscription())
    assert r.status_code == 201, r.text
    again = APPLE.subscription() | {"keys": Device().subscription()["keys"]}
    assert client.post("/v1/push/subscriptions", json=again).status_code == 201
    (sub,) = _subs(seed)  # upserted by endpoint
    assert sub["endpoint"] == APPLE.endpoint and sub["p256dh"] == again["keys"]["p256dh"]
    rows = audit_rows()
    assert "push.subscribe" in [row["op"] for row in rows]
    assert APPLE.endpoint not in json.dumps(rows)  # never the endpoint
    r = client.request("DELETE", "/v1/push/subscriptions", json={"endpoint": APPLE.endpoint})
    assert r.status_code == 204
    assert _subs(seed) == []


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://web.push.apple.com/made-up",
        "https://10.0.0.1/made-up",
        "https://fcm.googleapis.com.evil.example/made-up",
        "https://web.push.apple.com:8443/made-up",
        "https://user@web.push.apple.com/made-up",
        "http://push-stub:8090/push/made-up",  # not allowed unless [push] allow_test_host
    ],
)
def test_review_focus_5_a_subscription_to_an_internal_address_is_refused(
    client: TestClient, seed: Seed, endpoint: str
) -> None:
    r = client.post("/v1/push/subscriptions", json=APPLE.subscription() | {"endpoint": endpoint})
    assert r.status_code == 422
    assert r.json()["error"]["message"] == "This push service is not one Clear sends to."
    assert _subs(seed) == []


@pytest.mark.parametrize(
    "keys",
    [
        {"p256dh": "AAAA", "auth": APPLE.subscription()["keys"]["auth"]},
        {"p256dh": APPLE.p256dh, "auth": "AAAA"},
        {"p256dh": "not base64 !", "auth": APPLE.subscription()["keys"]["auth"]},
    ],
)
def test_a_subscription_with_bad_keys_is_refused(
    client: TestClient, seed: Seed, keys: dict[str, str]
) -> None:
    r = client.post("/v1/push/subscriptions", json={"endpoint": APPLE.endpoint, "keys": keys})
    assert r.status_code == 422
    assert _subs(seed) == []


@pytest.mark.config(push_allow_test_host=True)
def test_the_test_host_is_allowed_only_when_the_config_says(client: TestClient, seed: Seed) -> None:
    stub = APPLE.subscription() | {"endpoint": "http://push-stub:8090/push/made-up"}
    assert client.post("/v1/push/subscriptions", json=stub).status_code == 201


def test_push_routes_need_a_session(anon: TestClient) -> None:
    for method, path in (
        ("GET", "/v1/push/key"),
        ("POST", "/v1/push/subscriptions"),
        ("DELETE", "/v1/push/subscriptions"),
        ("POST", "/v1/push/test"),
    ):
        r = anon.request(method, path)
        assert (r.status_code, r.json()["error"]["code"]) == (401, "not_signed_in"), path


def test_push_writes_are_refused_across_sites(client: TestClient, seed: Seed) -> None:
    for method, path, body in (
        ("POST", "/v1/push/subscriptions", APPLE.subscription()),
        ("DELETE", "/v1/push/subscriptions", {"endpoint": APPLE.endpoint}),
        ("POST", "/v1/push/test", None),
    ):
        r = client.request(method, path, json=body, headers={"Origin": "https://evil.example"})
        assert (r.status_code, r.json()["error"]["code"]) == (403, "cross_site_request"), path
    assert _subs(seed) == []
    assert seed.g.ops.execute("SELECT count(*) FROM notice").fetchone()[0] == 0


def test_test_message_is_sent_on_request_only(client: TestClient, seed: Seed) -> None:
    stub = PushStub(now=AT_EIGHT)
    stub.add(APPLE)
    assert client.post("/v1/push/subscriptions", json=APPLE.subscription()).status_code == 201
    key = ec.generate_private_key(ec.SECP256R1())
    cfg = client.app.state.cfg  # type: ignore[attr-defined]
    with stub.client() as http:
        assert daily.run_tests(seed.g.ops, key, http, cfg, AT_EIGHT) == 0
        assert client.post("/v1/push/test").status_code == 202
        assert daily.run_tests(seed.g.ops, key, http, cfg, AT_EIGHT) == 1
    (got,) = stub.received
    assert got.payload["title"] == "Clear"
    kinds = [tuple(r) for r in seed.g.ops.execute("SELECT kind, outcome FROM notice")]
    assert kinds == [("test", "sent")]


def test_nfr_8_6_off_means_nothing_sent_and_everything_else_works(
    client: TestClient, seed: Seed
) -> None:
    stub = PushStub(now=AT_EIGHT)
    stub.add(APPLE)
    _public_key(seed)
    assert client.post("/v1/push/subscriptions", json=APPLE.subscription()).status_code == 201
    bill(seed, 1, NOTICE)
    seed.cycle()
    assert client.get("/v1/settings/reminder").json()["on"] is False
    assert client.get("/v1/status").json()["reminders"] == "off"
    key = ec.generate_private_key(ec.SECP256R1())
    cfg = client.app.state.cfg  # type: ignore[attr-defined]
    with stub.client() as http:
        for hours in (0, 1, 30):
            now = AT_EIGHT + timedelta(hours=hours)
            daily.run_daily(seed.g.conn, seed.g.ops, seed.g.db.audit, key, http, cfg, now)
    assert stub.calls == 0
    # Everything else still works.
    assert client.post("/v1/captures", data={"text": "made-up note while off"}).status_code == 201
    assert client.get("/v1/today").json()["actions"]
    assert client.get("/v1/calendar").status_code == 200
    # On again, and the status says so.
    assert (
        client.put("/v1/settings/reminder", json={"on": True, "time": "08:00"}).status_code == 200
    )
    assert client.get("/v1/status").json()["reminders"] == "on at 08:00"


def test_no_key_means_reminders_off_and_status_says_so(client: TestClient, seed: Seed) -> None:
    assert (
        client.put("/v1/settings/reminder", json={"on": True, "time": "08:00"}).status_code == 200
    )
    assert client.post("/v1/push/subscriptions", json=APPLE.subscription()).status_code == 201
    assert client.get("/v1/push/key").json() == {"public_key": None}
    assert client.get("/v1/status").json()["reminders"] == "no push key"
    stub = PushStub(now=AT_EIGHT)
    stub.add(APPLE)
    bill(seed, 1, NOTICE)
    seed.cycle()
    cfg = client.app.state.cfg  # type: ignore[attr-defined]
    with stub.client() as http:
        got = daily.run_daily(seed.g.conn, seed.g.ops, seed.g.db.audit, None, http, cfg, AT_EIGHT)
    assert got == "off" and stub.calls == 0
    # Nothing else stops: capture and Today still answer.
    assert client.post("/v1/captures", data={"text": "made-up note, no key"}).status_code == 201
    assert client.get("/v1/today").status_code == 200
