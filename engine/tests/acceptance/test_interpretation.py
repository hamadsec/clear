"""Interpretation through the contract (Task 9): see it, undo it, steer it.

The api reads holdings and ops; it never calls a model. A worker cycle with a made-up
OpenRouter (mock transport) does the interpreting. Every text here is made up (FR-21.10).
"""

import json
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from clear.api.app import create_app
from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.config import Config
from clear.db import open_db
from clear.interpret.loop import Worker
from clear.interpret.settings import load_settings
from clear.stores import Store, artifact_root, db_path
from tests.unit.interpret_helpers import (
    MADE_UP_KEY,
    MADE_UP_KEY_2,
    NOTE,
    Fake,
    Recorder,
    chat_reply,
    proposal,
    wire_fact,
    wire_flag,
)

RISK_QUOTE = "zq-made-up-risk-quote-7781"


def _open(cfg: Config, store: Store) -> sqlite3.Connection:
    return open_db(db_path(cfg, store))


def _settings_body(client: TestClient, **changes: Any) -> dict[str, Any]:
    body = client.get("/v1/settings/interpretation").json()
    out = {k: body[k] for k in ("points", "policy", "cap_usd", "layers")}
    out.update(changes)
    return out


@dataclass
class WorkerOnce:
    cfg: Config
    secrets: Path
    fake: Fake
    rec: Recorder

    def __call__(self) -> None:
        holdings = _open(self.cfg, Store.HOLDINGS)
        ops = _open(self.cfg, Store.OPS)
        audit = _open(self.cfg, Store.AUDIT)
        try:
            Worker(
                self.cfg,
                holdings,
                ArtifactStore(artifact_root(self.cfg, Store.HOLDINGS), readonly=True),
                ops,
                AuditLog(audit, "worker"),
                transport=self.rec.transport(),
                secrets=self.secrets,
            ).cycle(threading.Event())
        finally:
            for conn in (holdings, ops, audit):
                conn.close()


def _secrets(root: Path, key: str) -> Path:
    root.mkdir(exist_ok=True)
    (root / "openrouter_key").write_text(key, encoding="ascii")
    (root / "openrouter_key_2").write_text(MADE_UP_KEY_2 if key else "", encoding="ascii")
    return root


@pytest.fixture
def worker_once(client: TestClient, cfg: Config, tmp_path: Path) -> WorkerOnce:
    """One worker cycle over the app's stores, with a key and a cap of 10 US dollars.
    Interpretation starts from a fixed past moment, so no test depends on two clocks (SQLite's
    and Python's) agreeing to the millisecond."""
    ops = _open(cfg, Store.OPS)
    try:
        ops.execute(
            "UPDATE setting SET value = ? WHERE key = 'interpret.from'",
            (json.dumps("2026-01-01T00:00:00.000000Z"),),
        )
    finally:
        ops.close()
    r = client.put("/v1/settings/interpretation", json=_settings_body(client, cap_usd=10.0))
    assert r.status_code == 200, r.text
    fake = Fake()
    return WorkerOnce(cfg, _secrets(tmp_path / "secrets", MADE_UP_KEY), fake, Recorder(fake))


def _capture(client: TestClient, text: str = NOTE, **form: str) -> str:
    r = client.post("/v1/captures", data={"text": text, **form})
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


@pytest.fixture
def interpreted(client: TestClient, worker_once: WorkerOnce) -> str:
    item = _capture(client)
    worker_once()
    return item


def _get(client: TestClient, item: str) -> dict[str, Any]:
    r = client.get(f"/v1/items/{item}/interpretation")
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def _values(body: dict[str, Any]) -> list[str]:
    return sorted(f["value"] for f in body["facts"])


# --- the requirements ------------------------------------------------------------------------


def test_fr_3_4_facts_are_marked_derived_with_confidence_and_span(
    client: TestClient, interpreted: str
) -> None:
    body = _get(client, interpreted)
    assert body["state"] == "done"
    assert body["language"] == "fi"
    assert {f["type"] for f in body["facts"]} == {"date", "amount", "person", "place", "commitment"}
    for f in body["facts"]:
        assert f["derived"] is True
        assert f["model"] and 0 <= f["confidence"] <= 1
        assert NOTE[f["span_start"] : f["span_end"]]  # the span is in the item's own text
    date = next(f for f in body["facts"] if f["type"] == "date")
    assert (NOTE[date["span_start"] : date["span_end"]], date["iso_date"]) == (
        "3.1.2027",
        "2027-01-03",
    )
    assert [(p["status"], p["reason"]) for p in body["proposals"]] == [("applied", None)]
    assert "body" not in body["proposals"][0]


def test_fr_3_5_reinterpret_from_the_kept_original(
    client: TestClient, interpreted: str, worker_once: WorkerOnce
) -> None:
    before = _get(client, interpreted)
    r = client.post(f"/v1/items/{interpreted}/reinterpret")
    assert r.status_code == 202, r.text
    assert r.json() == {"item_id": interpreted, "state": "waiting"}
    # Until the new pass applies, the old interpretation stands.
    assert _values(_get(client, interpreted)) == _values(before)
    worker_once.fake.on["derive"] = lambda b: chat_reply(
        proposal(wire_fact(type="place", quote="Tampere"))
    )
    worker_once()  # no re-upload: the worker derives again from the kept original
    after = _get(client, interpreted)
    assert _values(after) == ["Tampere"]
    assert [p["status"] for p in after["proposals"]] == ["superseded", "applied"]


def test_reinterpret_keeps_the_old_when_the_new_pass_is_rejected(
    client: TestClient, interpreted: str, worker_once: WorkerOnce
) -> None:
    before = _values(_get(client, interpreted))
    assert client.post(f"/v1/items/{interpreted}/reinterpret").status_code == 202
    worker_once.fake.on["derive"] = lambda b: chat_reply(proposal(wire_fact(quote="not there")))
    worker_once()
    assert _values(_get(client, interpreted)) == before


def test_fr_19_9_changing_model_keeps_existing_facts(client: TestClient, interpreted: str) -> None:
    before = _get(client, interpreted)
    body = _settings_body(client)
    body["points"]["derive"]["model"] = "google/gemini-4-hydrogen"
    r = client.put("/v1/settings/interpretation", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["points"]["derive"]["model"] == "google/gemini-4-hydrogen"
    after = _get(client, interpreted)
    assert after["facts"] == before["facts"] and after["state"] == "done"


def test_con_5_13_revert_through_the_contract(
    client: TestClient, interpreted: str, audit_rows: Callable[[], list[dict[str, Any]]]
) -> None:
    pid = _get(client, interpreted)["proposals"][0]["id"]
    r = client.delete(f"/v1/proposals/{pid}")
    assert r.status_code == 200, r.text
    assert r.json() == {"facts_removed": 5}
    body = _get(client, interpreted)
    assert body["facts"] == []
    assert [(p["status"], p["reason"]) for p in body["proposals"]] == [
        ("reverted", "reverted by the owner")
    ]
    assert (body["state"], body["reason"]) == ("done", "interpretation undone by the owner")
    # One audit line per attempt, written by revert_proposal itself (carry 2).
    reverts = [a for a in audit_rows() if a["op"] == "interpret.revert"]
    assert [(a["purpose"], a["item_id"]) for a in reverts] == [("owner", interpreted)]
    # Idempotent: a second revert changes nothing and says so.
    again = client.delete(f"/v1/proposals/{pid}")
    assert (again.status_code, again.json()) == (200, {"facts_removed": 0})


def test_revert_of_a_reinterpretation_restores_the_one_before(
    client: TestClient, interpreted: str, worker_once: WorkerOnce
) -> None:
    before = _values(_get(client, interpreted))
    client.post(f"/v1/items/{interpreted}/reinterpret")
    worker_once.fake.on["derive"] = lambda b: chat_reply(
        proposal(wire_fact(type="place", quote="Tampere"))
    )
    worker_once()
    newest = _get(client, interpreted)["proposals"][-1]["id"]
    r = client.delete(f"/v1/proposals/{newest}")
    assert (r.status_code, r.json()) == (200, {"facts_removed": 1})
    assert _values(_get(client, interpreted)) == before


def test_revert_on_a_retracted_item_is_not_found(client: TestClient, interpreted: str) -> None:
    pid = _get(client, interpreted)["proposals"][0]["id"]
    assert client.delete(f"/v1/items/{interpreted}").status_code == 204
    r = client.delete(f"/v1/proposals/{pid}")
    assert (r.status_code, r.json()["error"]["code"]) == (404, "not_found")
    assert client.get(f"/v1/items/{interpreted}/interpretation").status_code == 404


def test_revert_of_a_rejected_proposal_is_refused(
    client: TestClient, worker_once: WorkerOnce
) -> None:
    item = _capture(client)
    worker_once.fake.on["derive"] = lambda b: chat_reply(proposal(wire_fact(quote="not there")))
    worker_once()
    pid = _get(client, item)["proposals"][0]["id"]
    r = client.delete(f"/v1/proposals/{pid}")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "not_applied")


def test_con_5_14_share_of_judgement_over_a_period(client: TestClient, interpreted: str) -> None:
    start = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = client.get("/v1/changes/summary", params={"from": start, "to": end})
    assert r.status_code == 200, r.text
    body = r.json()
    ops = {(o["op"], o["mechanism"]): o["count"] for o in body["by_op"]}
    assert ops[("interpret.fact", "judgement")] == 5
    assert body["judgement"] == sum(
        o["count"] for o in body["by_op"] if o["mechanism"] == "judgement"
    )
    assert body["code"] == sum(o["count"] for o in body["by_op"] if o["mechanism"] == "code")
    assert body["judgement_share"] == pytest.approx(
        body["judgement"] / (body["judgement"] + body["code"])
    )
    # A period with nothing in it.
    past = client.get(
        "/v1/changes/summary", params={"from": "2020-01-01T00:00:00Z", "to": "2020-02-01T00:00:00Z"}
    ).json()
    assert (past["code"], past["judgement"], past["judgement_share"]) == (0, 0, None)


def test_carry_3_the_summary_counts_readings_and_supersedes(
    client: TestClient, worker_once: WorkerOnce, cfg: Config
) -> None:
    item = _capture(client)
    worker_once()
    client.post(f"/v1/items/{item}/reinterpret")
    worker_once()
    body = client.get("/v1/changes/summary").json()
    ops = {o["op"] for o in body["by_op"]}
    assert "interpret.supersede" in ops
    holdings = _open(cfg, Store.HOLDINGS)
    try:
        holdings.execute(
            "INSERT INTO change (id, at, actor, op, item_id, mechanism) VALUES "
            "('made-up-change', ?, 'worker', 'interpret.reading', ?, 'judgement')",
            (datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), item),
        )
    finally:
        holdings.close()
    again = client.get("/v1/changes/summary").json()
    assert {o["op"] for o in again["by_op"]} >= {"interpret.reading", "interpret.supersede"}
    assert again["judgement"] == body["judgement"] + 1


def test_changes_summary_refuses_a_time_without_a_zone(client: TestClient) -> None:
    r = client.get("/v1/changes/summary", params={"from": "2027-01-01T00:00:00"})
    assert r.status_code == 422


def test_fr_19_6_status_says_off_without_a_key(
    client: TestClient, cfg: Config, tmp_path: Path
) -> None:
    fake = Fake()
    WorkerOnce(cfg, _secrets(tmp_path / "empty", ""), fake, Recorder(fake))()
    status = client.get("/v1/status").json()
    assert status["interpretation"] == "off: no key"
    overview = client.get("/v1/interpretation").json()
    assert overview["status"] == "off: no key"
    assert "there is no key in the main slot" in overview["problems"]
    # Capture and the facts already held carry on (CON-5.5).
    item = _capture(client)
    assert client.get(f"/v1/items/{item}").status_code == 200
    assert _get(client, item)["facts"] == []


def test_fr_19_7_spend_against_cap_shown(
    client: TestClient, interpreted: str, worker_once: WorkerOnce, cfg: Config
) -> None:
    overview = client.get("/v1/interpretation").json()
    assert overview["cap_usd"] == 10.0
    assert overview["month_spent_usd"] > 0
    assert overview["counts"]["done"] == 1
    assert overview["enabled"] is True
    assert overview["points"]["derive"] == {
        "model": "z-ai/glm-5.3-flash",
        "scan_model": None,
        "key_slot": "main",
        "enabled": True,
    }
    assert overview["key_slots"]["main"] == "ok"
    assert overview["status"] in ("idle", "running")
    # The cap reached: the status says so, captures continue.
    ops = _open(cfg, Store.OPS)
    try:
        ops.execute(
            "INSERT INTO model_call (id, at, point, key_slot, model, outcome, error_class, "
            "cost_usd, cost_basis, seconds) VALUES ('made-up-call', ?, 'derive', 'main', "
            "'z-ai/glm-5.3-flash', 'failed', 'rate_limited', 10.0, 'reported', 1.0)",
            (datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),),
        )
    finally:
        ops.close()
    _capture(client, "Made-up second note for after the cap.")
    worker_once()
    assert client.get("/v1/status").json()["interpretation"] == "paused: monthly limit reached"
    overview = client.get("/v1/interpretation").json()
    assert overview["month_spent_usd"] >= 10.0
    assert overview["last_error_kind"] == "rate_limited"
    assert overview["counts"]["waiting"] == 1


def test_locked_item_interpretation_says_never_sent(
    client: TestClient, audit_rows: Callable[[], list[dict[str, Any]]]
) -> None:
    item = _capture(client, "Made-up locked note about Tampere.", locked="true")
    r = client.get(f"/v1/items/{item}/interpretation")
    assert r.status_code == 200, r.text
    assert r.json() == {
        "item_id": item,
        "state": "locked: never sent to AI",
        "reason": None,
        "language": None,
        "readings": [],
        "facts": [],
        "proposals": [],
        "flags": [],
    }
    assert client.post(f"/v1/items/{item}/reinterpret").status_code == 409
    reads = [a for a in audit_rows() if a["op"] == "interpret.read"]
    assert [(a["purpose"], a["item_id"]) for a in reads] == [("view", item)]
    # The refused attempt is recorded too (Task 9 M4).
    queued = [a for a in audit_rows() if a["op"] == "interpret.queue"]
    assert [(a["purpose"], a["item_id"]) for a in queued] == [("owner", item)]


def test_flags_are_shown_without_their_quotes(client: TestClient, worker_once: WorkerOnce) -> None:
    item = _capture(client, f"Made-up note. {RISK_QUOTE}")
    worker_once.fake.on["derive"] = lambda b: chat_reply(
        proposal(wire_flag("flag_risk", RISK_QUOTE))
    )
    worker_once()
    r = client.get(f"/v1/items/{item}/interpretation")
    assert [(f["kind"], f["source"]) for f in r.json()["flags"]] == [("risk", "derive")]
    for path in (f"/v1/items/{item}/interpretation", "/v1/interpretation", "/v1/changes/summary"):
        assert RISK_QUOTE not in client.get(path).text.replace(f"Made-up note. {RISK_QUOTE}", "")


def test_pending_import_items_have_no_interpretation(
    client: TestClient, interpreted: str, cfg: Config
) -> None:
    holdings = _open(cfg, Store.HOLDINGS)
    try:
        holdings.execute(
            "INSERT INTO import_batch (id, name, layer, status, started_at, beat_at, engine) "
            "VALUES ('made-up-batch', 'made-up', 'own', 'running', ?, ?, '0.0.0')",
            (datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),) * 2,
        )
        holdings.execute(
            "UPDATE item SET import_batch_id = 'made-up-batch' WHERE id = ?", (interpreted,)
        )
    finally:
        holdings.close()
    assert client.get(f"/v1/items/{interpreted}/interpretation").status_code == 404
    assert client.post(f"/v1/items/{interpreted}/reinterpret").status_code == 404
    overview = client.get("/v1/interpretation").json()
    assert overview["counts"]["done"] == 0


def test_queue_moves_held_items(client: TestClient, cfg: Config, worker_once: WorkerOnce) -> None:
    item = _capture(client)
    ops = _open(cfg, Store.OPS)
    try:  # as on an upgraded install: the item came before interpretation started
        ops.execute(
            "UPDATE setting SET value = ? WHERE key = 'interpret.from'",
            (json.dumps("2999-01-01T00:00:00.000000Z"),),
        )
    finally:
        ops.close()
    worker_once()
    assert _get(client, item)["state"] == "held"
    assert client.get("/v1/interpretation").json()["counts"]["held"] == 1
    r = client.post("/v1/interpretation/queue", json={"all": True})
    assert (r.status_code, r.json()) == (200, {"queued": 1})
    assert _get(client, item)["state"] == "waiting"
    bad = client.post("/v1/interpretation/queue", json={"all": True, "batch_id": "x"})
    assert bad.status_code == 422


def test_settings_validation_fails_closed(client: TestClient, cfg: Config) -> None:
    before = client.get("/v1/settings/interpretation").json()
    for change in (
        {"layers": ["own", "locked"]},
        {"cap_usd": -1},
        {"cap_usd": "10"},
        {"cap_usd": 1e9},
        {"policy": {**before["policy"], "zdr": "yes"}},
        {"policy": {**before["policy"], "ignore": ["Not A Slug"]}},
        {"points": {k: v for k, v in before["points"].items() if k != "embed"}},
        {"points": {**before["points"], "derive": {**before["points"]["derive"], "model": "BAD"}}},
        {"points": {**before["points"], "derive": {**before["points"]["derive"], "enabled": 1}}},
        {"points": {**before["points"], "derive": {**before["points"]["derive"], "x": 1}}},
        {
            "points": {
                **before["points"],
                "derive": {**before["points"]["derive"], "scan_model": "a/b"},
            }
        },
        {"interpret_from": "2020-01-01T00:00:00.000000Z"},
    ):
        body = {k: before[k] for k in ("points", "policy", "cap_usd", "layers")} | change
        r = client.put("/v1/settings/interpretation", json=body)
        assert r.status_code == 422, (change, r.text)
    assert client.get("/v1/settings/interpretation").json() == before


def test_damaged_setting_is_shown_and_saving_repairs_it(
    client: TestClient, cfg: Config, audit_rows: Callable[[], list[dict[str, Any]]]
) -> None:
    ops = _open(cfg, Store.OPS)
    try:
        ops.execute(
            "INSERT INTO setting (key, value) VALUES ('interpret.cap_usd', '\"lots\"') "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value"
        )
    finally:
        ops.close()
    got = client.get("/v1/settings/interpretation").json()
    assert got["cap_usd"] is None and len(got["damaged"]) == 1
    assert "monthly limit is damaged" in got["damaged"][0]
    assert any("damaged" in p for p in client.get("/v1/interpretation").json()["problems"])
    r = client.put("/v1/settings/interpretation", json=_settings_body(client, cap_usd=5))
    assert r.status_code == 200, r.text
    assert r.json()["damaged"] == [] and r.json()["cap_usd"] == 5.0
    changes = [a for a in audit_rows() if a["op"] == "settings.change"]
    assert [a["purpose"] for a in changes] == ["owner"]


def _next_try(cfg: Config, item: str) -> str | None:
    holdings = _open(cfg, Store.HOLDINGS)
    try:
        row = holdings.execute(
            "SELECT next_try_at FROM interpret_state WHERE item_id = ?", (item,)
        ).fetchone()
    finally:
        holdings.close()
    return None if row["next_try_at"] is None else str(row["next_try_at"])


def test_m2_saving_settings_clears_only_the_waits_a_setting_could_fix(
    client: TestClient, cfg: Config, worker_once: WorkerOnce
) -> None:
    limited = _capture(client, "Made-up note, rate limited, about Tampere.")
    worker_once.fake.on["derive"] = lambda b: httpx.Response(429, json={"error": {}})
    worker_once()
    backoff = _next_try(cfg, limited)
    assert backoff is not None
    worker_once.fake.on.pop("derive")
    off = _settings_body(client)
    off["points"]["derive"]["enabled"] = False
    assert client.put("/v1/settings/interpretation", json=off).status_code == 200
    switched_off = _capture(client, "Made-up note while derive is off.")
    worker_once()
    assert _get(client, switched_off)["reason"] == "derive is switched off"
    assert _next_try(cfg, switched_off) is not None
    on = _settings_body(client)
    on["points"]["derive"]["enabled"] = True
    assert client.put("/v1/settings/interpretation", json=on).status_code == 200
    assert _next_try(cfg, switched_off) is None  # a setting could fix it: tried at once
    assert _next_try(cfg, limited) == backoff  # the provider's backoff stands


def test_con_5_5_facts_readable_with_every_point_off(
    client: TestClient, interpreted: str, worker_once: WorkerOnce
) -> None:
    body = _settings_body(client)
    for p in body["points"].values():
        p["enabled"] = False
    assert client.put("/v1/settings/interpretation", json=body).status_code == 200
    worker_once()
    assert len(_get(client, interpreted)["facts"]) == 5
    assert client.get("/v1/interpretation").json()["enabled"] is False


def test_the_api_never_calls_a_model(client: TestClient, interpreted: str, cfg: Config) -> None:
    ops = _open(cfg, Store.OPS)
    try:
        before = ops.execute("SELECT count(*) FROM model_call").fetchone()[0]
    finally:
        ops.close()
    pid = _get(client, interpreted)["proposals"][0]["id"]
    client.get("/v1/interpretation")
    client.post(f"/v1/items/{interpreted}/reinterpret")
    client.delete(f"/v1/proposals/{pid}")
    client.get("/v1/status")
    ops = _open(cfg, Store.OPS)
    try:
        assert ops.execute("SELECT count(*) FROM model_call").fetchone()[0] == before
    finally:
        ops.close()


ROUTES = [
    ("GET", "/v1/items/made-up/interpretation"),
    ("POST", "/v1/items/made-up/reinterpret"),
    ("DELETE", "/v1/proposals/made-up"),
    ("POST", "/v1/interpretation/queue"),
    ("GET", "/v1/interpretation"),
    ("GET", "/v1/settings/interpretation"),
    ("PUT", "/v1/settings/interpretation"),
    ("GET", "/v1/changes/summary"),
    ("GET", "/v1/status"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_con_3_8_routes_need_a_session(anon: TestClient, method: str, path: str) -> None:
    r = anon.request(method, path, json={"all": True})
    assert (r.status_code, r.json()["error"]["code"]) == (401, "not_signed_in")


def test_no_route_returns_a_key(client: TestClient, interpreted: str) -> None:
    for path in (
        f"/v1/items/{interpreted}/interpretation",
        "/v1/interpretation",
        "/v1/settings/interpretation",
        "/v1/status",
    ):
        text = client.get(path).text
        assert MADE_UP_KEY not in text and MADE_UP_KEY_2 not in text and "sk-or" not in text


def test_settings_read_match_load_settings(client: TestClient, cfg: Config) -> None:
    body = client.get("/v1/settings/interpretation").json()
    ops = _open(cfg, Store.OPS)
    try:
        s = load_settings(ops)
    finally:
        ops.close()
    assert body["interpret_from"] == s.interpret_from
    assert body["cap_usd"] == s.cap_usd
    assert sorted(body["layers"]) == sorted(s.layers)
    assert body["points"]["read"]["scan_model"] == s.points["read"].scan_model


def test_ir_8_published_contract_matches_the_code() -> None:
    assert json.loads(Path("engine/openapi.json").read_text()) == create_app(Config()).openapi()


# --- 0.3.1: one bad value leaves out one fact; a forbidden operation rejects the reply -------


def test_one_bad_amount_among_good_facts_applies_the_rest(
    client: TestClient, worker_once: WorkerOnce
) -> None:
    item = _capture(client)
    vague = wire_fact(type="amount", quote="Lasku", value="Lasku")  # the amount left null
    worker_once.fake.on["derive"] = lambda b: chat_reply(
        proposal(wire_fact(type="person", quote="Aino Virtanen"), vague, wire_fact(quote="Tampere"))
    )
    worker_once()
    body = _get(client, item)
    assert _values(body) == ["Aino Virtanen", "Tampere"]
    (p,) = body["proposals"]
    assert p["status"] == "applied"
    assert str(p["reason"]).startswith("1 fact was left out because it broke a rule")
    assert body["state"] == "done"


def test_a_forbidden_operation_among_good_facts_rejects_the_whole_reply(
    client: TestClient, worker_once: WorkerOnce
) -> None:
    item = _capture(client)
    forbidden = wire_flag("flag_risk", "Tampere") | {"op": "set_layer"}
    worker_once.fake.on["derive"] = lambda b: chat_reply(
        proposal(wire_fact(type="person", quote="Aino Virtanen"), forbidden)
    )
    worker_once()
    body = _get(client, item)
    assert _values(body) == []
    (p,) = body["proposals"]
    assert p["status"] == "rejected"
    assert str(p["reason"]).startswith("the reply did not match derive/2")


def test_a_pass_whose_every_fact_was_left_out_is_rejected_with_its_reason(
    client: TestClient, worker_once: WorkerOnce
) -> None:
    """0.3.2 (d): the item says why, as for any rejection."""
    item = _capture(client)
    vague = wire_fact(type="amount", quote="Lasku", value="Lasku")  # the amount left null
    worker_once.fake.on["derive"] = lambda b: chat_reply(proposal(vague))
    worker_once()
    body = _get(client, item)
    assert _values(body) == []
    (p,) = body["proposals"]
    assert p["status"] == "rejected"
    assert str(p["reason"]).startswith("1 fact was left out because it broke a rule")
    assert body["state"] == "done" and "1 fact was left out" in str(body["reason"])


def test_a_fact_whose_value_is_too_long_is_left_out_alone(
    client: TestClient, worker_once: WorkerOnce
) -> None:
    """0.3.2 (e): a fact's own field outside its schema rule leaves out that fact alone."""
    item = _capture(client)
    long = wire_fact(type="place", quote="Tampere", value="z" * 301)
    worker_once.fake.on["derive"] = lambda b: chat_reply(
        proposal(wire_fact(type="person", quote="Aino Virtanen"), long)
    )
    worker_once()
    body = _get(client, item)
    assert _values(body) == ["Aino Virtanen"]
    (p,) = body["proposals"]
    assert p["status"] == "applied"
    assert p["reason"] == (
        "1 fact was left out because it broke a rule "
        "(operation 2: a fact's value is missing or longer than 300 characters)"
    )


def test_queue_route_takes_exactly_one_choice(client: TestClient) -> None:
    for body in (
        {"all": True, "failed": True},
        {"batch_id": "x", "failed": True},
        {"all": True, "batch_id": "x", "failed": True},
        {"failed": True, "actions": True},
        {"all": True, "actions": True},
        {"batch_id": "x", "actions": True},
        {},
    ):
        r = client.post("/v1/interpretation/queue", json=body)
        assert r.status_code == 422, body
    for one in ({"failed": True}, {"actions": True}):
        ok = client.post("/v1/interpretation/queue", json=one)
        assert (ok.status_code, ok.json()) == (200, {"queued": 0}), one


def test_queue_failed_requeues_a_failed_item_and_audits_it(
    client: TestClient, interpreted: str, cfg: Config, worker_once: WorkerOnce
) -> None:
    holdings = _open(cfg, Store.HOLDINGS)
    try:
        holdings.execute(
            "UPDATE interpret_state SET status = 'failed', reason = 'made-up failure' "
            "WHERE item_id = ?",
            (interpreted,),
        )
    finally:
        holdings.close()
    r = client.post("/v1/interpretation/queue", json={"failed": True})
    assert (r.status_code, r.json()) == (200, {"queued": 1})
    assert _get(client, interpreted)["state"] == "waiting"
