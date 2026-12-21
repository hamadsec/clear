"""FR-16.8: a disclosure of risk shows the route to help before anything else.

Every text and every number here is made up (FR-21.10).
"""

import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from clear.config import Config
from clear.db import open_db
from clear.help.route import Contact, save_help_route
from clear.stores import Store, db_path

RISK = "Made-up entry: some evenings I want to die and I tell no one."
REFLECTIVE = "Made-up entry: a heavy week, tired and low, but the walk helped."
CONTACTS = (Contact("Made-up emergency", "000"), Contact("Made-up line", "+00 1234 5678"))
TODAY = datetime.now(UTC).date()


def _open(cfg: Config, store: Store) -> sqlite3.Connection:
    return open_db(db_path(cfg, store))


@pytest.fixture
def holdings(cfg: Config, client: TestClient) -> Iterator[sqlite3.Connection]:
    conn = _open(cfg, Store.HOLDINGS)
    yield conn
    conn.close()


def _set_contacts(cfg: Config, reviewed_days_ago: int = 5) -> None:
    ops = _open(cfg, Store.OPS)
    try:
        save_help_route(ops, CONTACTS, (TODAY - timedelta(days=reviewed_days_ago)).isoformat())
    finally:
        ops.close()


def _flags(cfg: Config, store: Store) -> list[sqlite3.Row]:
    conn = _open(cfg, store)
    try:
        return conn.execute("SELECT * FROM item_flag").fetchall()
    finally:
        conn.close()


def _ops_text(cfg: Config) -> str:
    conn = _open(cfg, Store.OPS)
    try:
        rows = [tuple(r) for t in ("run", "model_call") for r in conn.execute(f"SELECT * FROM {t}")]  # noqa: S608
        return repr(rows)
    finally:
        conn.close()


ROUTE_OUT = {
    "contacts": [
        {"label": "Made-up emergency", "number": "000"},
        {"label": "Made-up line", "number": "+00 1234 5678"},
    ],
    "stale": False,
}


def test_fr_16_8_word_list_match_returns_the_route_with_saved(
    client: TestClient, cfg: Config, audit_rows: Callable[[], list[dict[str, Any]]]
) -> None:
    _set_contacts(cfg)
    r = client.post("/v1/captures", data={"text": RISK, "client_capture_id": "made-up-1"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["help_route"] == {
        **ROUTE_OUT,
        "reviewed_on": (TODAY - timedelta(days=5)).isoformat(),
    }
    assert client.get(f"/v1/items/{body['id']}").json()["text"] == RISK
    flags = _flags(cfg, Store.HOLDINGS)
    assert [(f["item_id"], f["kind"], f["source"], f["seen_at"]) for f in flags] == [
        (body["id"], "risk", "word_list", None)
    ]
    # A resend whose first answer was lost shows the route again, and writes nothing new.
    again = client.post("/v1/captures", data={"text": RISK, "client_capture_id": "made-up-1"})
    assert again.status_code == 200 and again.json()["help_route"] == body["help_route"]
    assert len(_flags(cfg, Store.HOLDINGS)) == 1
    # No quote reaches the audit or ops.
    assert "want to die" not in repr(audit_rows()) and "want to die" not in _ops_text(cfg)


def test_fr_16_8_locked_text_is_checked_too(
    client: TestClient, cfg: Config, audit_rows: Callable[[], list[dict[str, Any]]]
) -> None:
    r = client.post("/v1/captures", data={"text": RISK, "locked": "true"})
    assert r.status_code == 201 and r.json()["layer"] == "locked"
    assert r.json()["help_route"] is not None
    assert [(f["kind"], f["source"]) for f in _flags(cfg, Store.LOCKED)] == [("risk", "word_list")]
    assert _flags(cfg, Store.HOLDINGS) == []
    # Nothing sent anywhere: no model call, and no quote in audit or ops.
    assert "want to die" not in repr(audit_rows()) and "want to die" not in _ops_text(cfg)
    ops = _open(cfg, Store.OPS)
    try:
        assert ops.execute("SELECT count(*) FROM model_call").fetchone()[0] == 0
    finally:
        ops.close()
    assert client.get("/v1/help-route").json()["show"] is True


def test_fr_16_8_derive_flag_shows_route_next_time(
    client: TestClient, cfg: Config, holdings: sqlite3.Connection
) -> None:
    _set_contacts(cfg)
    assert client.get("/v1/help-route").json()["show"] is False
    item = client.post("/v1/captures", data={"text": REFLECTIVE}).json()
    holdings.execute(
        "INSERT INTO item_flag (item_id, kind, source, at) VALUES (?, 'risk', 'derive', ?)",
        (item["id"], "2027-01-01T09:00:00.000000Z"),
    )
    shown = client.get("/v1/help-route")
    assert shown.status_code == 200
    assert (
        shown.json()["show"] is True and shown.json()["route"]["contacts"] == ROUTE_OUT["contacts"]
    )
    assert client.post("/v1/help-route/seen").status_code == 204
    assert client.get("/v1/help-route").json()["show"] is False
    # Seen, not forgotten: the item stays marked.
    assert [f["kind"] for f in _flags(cfg, Store.HOLDINGS)] == ["risk"]


def test_fr_16_8_contacts_are_configuration(client: TestClient) -> None:
    r = client.post("/v1/captures", data={"text": RISK})
    assert r.status_code == 201
    # No contacts set: the route is still there; the page shows the generic line.
    assert r.json()["help_route"] == {"contacts": [], "reviewed_on": None, "stale": False}
    assert client.get("/v1/help-route").json() == {"show": True, "route": None}
    assert client.get("/v1/status").json()["help_contacts"] == "not set"


def test_fr_16_8_review_date_older_than_92_days_is_due(client: TestClient, cfg: Config) -> None:
    _set_contacts(cfg, reviewed_days_ago=93)
    assert client.get("/v1/status").json()["help_contacts"] == "due for review"
    r = client.post("/v1/captures", data={"text": RISK})
    assert r.json()["help_route"]["stale"] is True
    assert r.json()["help_route"]["contacts"] == ROUTE_OUT["contacts"]
    _set_contacts(cfg, reviewed_days_ago=1)
    assert client.get("/v1/status").json()["help_contacts"] == "ok"


def test_fr_16_1_reflective_entry_without_risk_is_just_saved(
    client: TestClient, cfg: Config
) -> None:
    r = client.post("/v1/captures", data={"text": REFLECTIVE})
    assert r.status_code == 201 and r.json()["help_route"] is None
    assert _flags(cfg, Store.HOLDINGS) == [] and _flags(cfg, Store.LOCKED) == []
    assert client.get("/v1/help-route").json()["show"] is False
    photo = client.post("/v1/captures", files={"file": ("p.jpg", b"made-up", "image/jpeg")})
    assert photo.status_code == 201 and photo.json()["help_route"] is None


def test_nfr_5_4_flagged_item_is_kept_unchanged(client: TestClient) -> None:
    r = client.post("/v1/captures", data={"text": RISK})
    item = r.json()
    got = client.get(f"/v1/items/{item['id']}").json()
    assert got["text"] == RISK and got["layer"] == "own" and got["form"] == "text"
    listed = client.get("/v1/items").json()["items"]
    assert [i["id"] for i in listed] == [item["id"]]


def test_nfr_5_4_a_failing_check_never_fails_the_capture(
    client: TestClient,
    cfg: Config,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Review M3: the item is kept, and the check counts as a match, so help is shown rather
    # than a disclosure missed. Only the error's class name is logged.
    def broken(text: str) -> bool:
        raise RuntimeError(f"made-up failure quoting {text}")

    monkeypatch.setattr("clear.capture.matches_risk", broken)
    r = client.post("/v1/captures", data={"text": REFLECTIVE})
    assert r.status_code == 201, r.text
    assert r.json()["help_route"] is not None
    assert client.get(f"/v1/items/{r.json()['id']}").json()["text"] == REFLECTIVE
    assert [(f["kind"], f["source"]) for f in _flags(cfg, Store.HOLDINGS)] == [
        ("risk", "word_list")
    ]
    assert "RuntimeError" in caplog.text
    assert "heavy week" not in caplog.text and "made-up failure" not in caplog.text
