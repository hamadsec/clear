"""Ask through the contract (Phase 4 Task 3): the api, the askline channel, the worker's server,
the real index and a made-up OpenRouter. FR-6.1 to 6.3, 6.7, 6.8; FR-11.2 to 11.4; FR-13.7;
NFR-9.4; Review Focus 1, 3 and 5. Every text here is made up (FR-21.10)."""

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from clear.config import Config
from clear.db import open_db
from clear.interpret.settings import load_settings, save_settings
from clear.search import client as ask_client
from clear.search.ask import CATCHING_UP, CHANGED, NOTHING, WITHHELD
from clear.search.passages import ASK_EXCERPTS
from clear.stores import Store, db_path
from tests.acceptance.ask_bench import WorkerStub, excerpts_of
from tests.unit.interpret_helpers import stamp


def ask(c: TestClient, question: str, **extra: Any) -> dict[str, Any]:
    r = c.post("/v1/ask", json={"question": question, **extra})
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def item_text(c: TestClient, item_id: str) -> str:
    r = c.get(f"/v1/items/{item_id}")
    assert r.status_code == 200
    return str(r.json()["text"])


def set_layers(cfg: Config, layers: set[str]) -> None:
    ops = open_db(db_path(cfg, Store.OPS))
    try:
        save_settings(ops, replace(load_settings(ops), layers=frozenset(layers)))  # type: ignore[arg-type]
    finally:
        ops.close()


def test_fr_6_1_question_gets_the_owners_own_passages(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    key = worker_stub.note("Made-up: the spare key is under the blue flowerpot.")
    worker_stub.note("Made-up: the tram to the harbour leaves at noon.")
    worker_stub.index()
    body = ask(client, "where is the spare key")
    assert body["outcome"] == "answered"
    (quote,) = body["quotes"]
    assert quote["item"]["id"] == key
    assert "flowerpot" in quote["text"]


def test_fr_6_2_every_quote_links_to_its_item_and_is_verbatim(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    worker_stub.note("Made-up: the boiler service is booked for Thursday morning.")
    doc = worker_stub.document("Made-up reading: the boiler warranty ends in June.")
    worker_stub.index()
    worker_stub.choose = lambda ex: list(range(len(ex)))
    body = ask(client, "boiler")
    assert len(body["quotes"]) == 2
    for q in body["quotes"]:
        base = item_text(client, q["item"]["id"]) if q["source"] == "original" else None
        if base is not None:
            assert q["text"] == base[q["start"] : q["end"]]
            assert (q["derived"], q["reading_kind"]) == (False, None)
        else:
            assert q["item"]["id"] == doc
            assert (
                q["text"]
                == "Made-up reading: the boiler warranty ends in June."[q["start"] : q["end"]]
            )
            assert (q["derived"], q["reading_kind"]) == (True, "pdf-text")
        assert isinstance(q["passage_id"], int)


def test_fr_6_3_nothing_held_is_said_plainly_after_widening(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    worker_stub.note("Made-up: the boat was painted green.")
    worker_stub.note(
        "Made-up: the boat has a red sail.", captured=datetime.now(UTC) - timedelta(days=400)
    )
    worker_stub.index()
    worker_stub.choose = lambda ex: []
    body = ask(client, "what colour is the boat")
    assert body == {"outcome": "nothing", "reason": NOTHING, "quotes": []}
    assert NOTHING == "Clear holds nothing that answers this."
    assert len(worker_stub.chats) == 2
    assert worker_stub.records()[-1]["tier"] == "all"


def test_fr_13_7_working_set_first_widening_recorded_not_narrated(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    old = worker_stub.note(
        "Made-up: the canoe is stored in the barn.",
        captured=datetime.now(UTC) - timedelta(days=500),
    )
    worker_stub.index()
    body = ask(client, "where is the canoe stored")
    assert [q["item"]["id"] for q in body["quotes"]] == [old]
    assert set(body) == {"outcome", "reason", "quotes"}  # no tier in the answer
    assert "tier" not in json.dumps(body) and "working" not in json.dumps(body)
    (rec,) = worker_stub.records()
    assert rec["tier"] == "all"


def test_fr_11_2_nfr_9_4_question_reads_a_bounded_slice(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    paragraph = "Made-up line about the silver teapot and its lid, kept for testing. " * 8
    for n in range(100):
        worker_stub.note("\n\n".join(f"{n}-{k}: {paragraph}" for k in range(100)))
    worker_stub.index()
    index = open_db(db_path(worker_stub.cfg, Store.INDEX), readonly=True)
    try:
        assert index.execute("SELECT count(*) FROM passage").fetchone()[0] >= 5_000
    finally:
        index.close()
    worker_stub.choose = lambda ex: []
    ask(client, "silver teapot lid")
    assert worker_stub.chats
    assert all(len(excerpts_of(b)) <= ASK_EXCERPTS for b in worker_stub.chats)
    (rec,) = worker_stub.records()
    assert rec["sent"] <= 2 * ASK_EXCERPTS


def test_fr_11_3_only_permitted_layers_are_sent(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    worker_stub.note("Made-up own note: the violin lesson is on Monday.")
    worker_stub.note("Made-up imported note: the violin shop closes early.", layer="external")
    worker_stub.index()
    set_layers(worker_stub.cfg, {"own"})
    worker_stub.choose = lambda ex: list(range(len(ex)))
    body = ask(client, "violin")
    assert worker_stub.sent and not any("shop" in t for t in worker_stub.sent)
    assert {q["item"]["layer"] for q in body["quotes"]} == {"own"}
    assert json.loads(worker_stub.records()[-1]["layers"]) == ["own"]


def test_fr_11_4_locked_matches_in_their_own_group_never_sent(
    client: TestClient, worker_stub: WorkerStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked_words = "zqlocked umbrella cellar"
    r = client.post(
        "/v1/captures", data={"text": f"Made-up secret: {locked_words} 4471.", "locked": "true"}
    )
    assert r.status_code == 201
    locked_id = r.json()["id"]
    worker_stub.note("Made-up open note: the umbrella hangs in the hall.")
    worker_stub.index()
    bodies: list[bytes] = []
    real = ask_client._send

    def record(url: str, token: str, data: bytes, timeout: float) -> Any:
        bodies.append(data)
        return real(url, token, data, timeout)

    monkeypatch.setattr(ask_client, "_send", record)
    worker_stub.choose = lambda ex: list(range(len(ex)))
    body = ask(client, "zqlocked umbrella cellar")
    found = client.get("/v1/search", params={"q": "zqlocked umbrella"}).json()
    assert [m["item"]["id"] for m in found["locked_matches"]] == [locked_id]
    assert locked_id not in json.dumps(found["matches"])
    assert bodies
    for raw in bodies:
        assert locked_id.encode() not in raw and b"4471" not in raw and b"secret" not in raw
        assert set(json.loads(raw)) == {"question", "layers", "from", "to"}
    for req in worker_stub.requests:
        assert b"4471" not in req.content and locked_id.encode() not in req.content
    assert all(q["item"]["id"] != locked_id for q in body["quotes"])


def test_fr_6_7_default_answer_has_no_model_text(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    worker_stub.note("Made-up: the dog's vaccination is due in April.")
    worker_stub.index()
    body = ask(client, "when is the vaccination due")
    assert set(body) == {"outcome", "reason", "quotes"}
    assert body["reason"] is None
    (q,) = body["quotes"]
    assert set(q) == {
        "item",
        "passage_id",
        "text",
        "source",
        "reading_kind",
        "derived",
        "start",
        "end",
    }
    assert q["text"] == item_text(client, q["item"]["id"])[q["start"] : q["end"]]


def test_fr_6_8_question_in_one_language_finds_another(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    finnish = "Hammaslääkäri on torstaina kello yhdeksän."
    item = worker_stub.note(finnish)
    worker_stub.note("Made-up: library book overdue.")  # shares no word with the question
    question = "when is the dentist"
    same = [1.0] + [0.0] * 767
    worker_stub.vectors = {finnish: same, question: same}
    worker_stub.index()
    body = ask(client, question)
    assert [q["item"]["id"] for q in body["quotes"]] == [item]
    assert worker_stub.sent[0] == finnish


def test_nfr_1_3_word_search_needs_no_worker_and_no_key(client: TestClient) -> None:
    r = client.post(
        "/v1/captures", data={"text": "Made-up: the garden hose is coiled by the shed."}
    )
    assert r.status_code == 201
    started = time.monotonic()
    found = client.get("/v1/search", params={"q": "garden hose"})
    assert found.status_code == 200
    assert time.monotonic() - started < 3
    asked = ask(client, "where is the garden hose")
    assert asked["outcome"] == "unavailable" and "cannot be reached" in asked["reason"]


def test_review_focus_1_retracted_item_never_quoted(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    item = worker_stub.note("Made-up: the ladder is behind the garage.")
    worker_stub.index()

    def gone() -> None:  # the item goes while the worker is choosing
        if worker_stub.chats and len(worker_stub.chats) == 1:
            worker_stub.retract(item)

    worker_stub.during = gone
    body = ask(client, "where is the ladder")
    assert body == {"outcome": "unavailable", "reason": CHANGED, "quotes": []}
    worker_stub.during = None
    body = ask(client, "where is the ladder")  # the index still has it, base does not
    assert body["quotes"] == [] and body["outcome"] in ("nothing", "catching_up")


def test_review_focus_1_reread_item_quoted_from_current_reading(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    doc = worker_stub.document("Made-up old reading: the meter number is wrong here.")
    worker_stub.index()
    worker_stub.reread(doc, "Made-up new reading: the meter number is right now.")
    body = ask(client, "meter number")  # not re-indexed yet: the old passage is never sent
    assert not any("old reading" in t for t in worker_stub.sent)
    assert body["quotes"] == []
    worker_stub.index()
    body = ask(client, "meter number")
    (q,) = body["quotes"]
    assert q["text"].startswith("Made-up new reading") and q["derived"] is True


@pytest.mark.parametrize("mode", ["down", "slow", "capped", "no_key"])
def test_review_focus_3_worker_down_slow_or_capped(
    client: TestClient,
    worker_stub: WorkerStub,
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_stub.note("Made-up: the snow shovel is in the cellar.")
    worker_stub.index()
    opened = track_api_connections(monkeypatch)
    held: list[int] = []
    if mode == "down":
        worker_stub.stop()
    elif mode == "slow":
        monkeypatch.setattr(ask_client, "ASK_TIMEOUT_S", 1.0)
        worker_stub.delay = 3.0
        worker_stub.during = lambda: held.append(len(opened()))
    elif mode == "capped":
        ops = open_db(db_path(worker_stub.cfg, Store.OPS))
        try:
            ops.execute(
                "INSERT INTO model_call (id, at, point, key_slot, model, outcome, cost_usd, "
                "cost_basis, seconds) VALUES ('seed', ?, 'derive', 'main', 'made/up', 'ok', "
                "50.0, 'reported', 1.0)",
                (stamp(datetime.now(UTC)),),
            )
        finally:
            ops.close()
    else:
        (worker_stub.secrets / "openrouter_key_2").write_text("", encoding="ascii")
    started = time.monotonic()
    body = ask(client, "where is the snow shovel")
    assert time.monotonic() - started < 31
    assert body["outcome"] == "unavailable" and body["quotes"] == []
    words = {
        "down": "cannot be reached",
        "slow": "longer than",
        "capped": "Ask is paused: the monthly limit is reached",
        "no_key": "no key",
    }[mode]
    assert words in body["reason"]
    assert client.get("/v1/search", params={"q": "snow shovel"}).status_code == 200
    if mode == "slow":
        assert held == [0], "the api held a database connection while waiting"


def track_api_connections(monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[object]]:
    """Every SQLite connection a request thread of the api opens, until it is closed."""
    live: dict[int, object] = {}
    lock = threading.Lock()
    real = sqlite3.connect

    class Tracked(sqlite3.Connection):
        def close(self) -> None:
            with lock:
                live.pop(id(self), None)
            super().close()

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real(*args, factory=Tracked, **kwargs)
        if threading.current_thread().name.startswith("clear-request"):
            with lock:
                live[id(conn)] = conn
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)

    def opened() -> list[object]:
        with lock:
            return list(live.values())

    return opened


def test_review_focus_5_catching_up_is_not_nothing(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    worker_stub.note("Made-up: an older note, indexed.")
    worker_stub.index()
    worker_stub.note("Made-up: the passport is in the top drawer.")  # not indexed yet
    worker_stub.choose = lambda ex: []
    body = ask(client, "where is the passport")
    assert body == {"outcome": "catching_up", "reason": CATCHING_UP, "quotes": []}


def _answer(client: TestClient, worker_stub: WorkerStub, question: str) -> list[int]:
    body = ask(client, question)
    return [q["passage_id"] for q in body["quotes"]]


def test_summary_never_stored_and_marked_ai(client: TestClient, worker_stub: WorkerStub) -> None:
    worker_stub.note("Made-up: the rent of 640 euros is due on 2027-04-01.")
    worker_stub.index()
    ids = _answer(client, worker_stub, "when is the rent due")
    text = "The rent, 640 euros, is due on 2027-04-01."
    worker_stub.summary = lambda ex: {"text": text, "cited": [0]}
    holdings = open_db(db_path(worker_stub.cfg, Store.HOLDINGS), readonly=True)
    try:
        dump = list(holdings.iterdump())
        r = client.post(
            "/v1/ask/summary", json={"question": "when is the rent due", "passage_ids": ids}
        )
        assert r.status_code == 200, r.text
        assert r.json() == {"text": text, "withheld_reason": None, "written_by": "AI"}
        assert list(holdings.iterdump()) == dump
    finally:
        holdings.close()
    for store in (Store.OPS, Store.AUDIT):
        conn = open_db(db_path(worker_stub.cfg, store), readonly=True)
        try:
            assert not any("640 euros" in line for line in conn.iterdump()), store
        finally:
            conn.close()


def test_summary_withheld_shows_the_fixed_reason(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    worker_stub.note("Made-up: the rent of 640 euros is due on 2027-04-01.")
    worker_stub.index()
    ids = _answer(client, worker_stub, "rent")
    worker_stub.summary = lambda ex: {"text": "The rent is 999 euros.", "cited": [0]}
    r = client.post("/v1/ask/summary", json={"question": "rent", "passage_ids": ids})
    assert r.json() == {"text": None, "withheld_reason": WITHHELD, "written_by": "AI"}
    assert WITHHELD == (
        "The summary was withheld because it contained something the quotes do not support."
    )


def test_summary_refuses_a_changed_or_locked_passage(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    item = worker_stub.note("Made-up: the gate code changes on Friday.")
    worker_stub.index()
    ids = _answer(client, worker_stub, "gate code")
    unknown = client.post("/v1/ask/summary", json={"question": "gate", "passage_ids": [987_654]})
    assert unknown.json()["withheld_reason"] == CHANGED and unknown.json()["text"] is None
    worker_stub.retract(item)
    r = client.post("/v1/ask/summary", json={"question": "gate", "passage_ids": ids})
    assert r.json() == {"text": None, "withheld_reason": CHANGED, "written_by": "AI"}


def test_risk_flagged_items_never_sent_to_choose_or_summary(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    risky = worker_stub.note("Made-up flagged note about the green lantern.", risk=True)
    worker_stub.note("Made-up plain note about the green lantern.")
    worker_stub.index()
    worker_stub.choose = lambda ex: list(range(len(ex)))
    body = ask(client, "green lantern")
    assert worker_stub.sent and not any("flagged" in t for t in worker_stub.sent)
    assert all(q["item"]["id"] != risky for q in body["quotes"])
    index = open_db(db_path(worker_stub.cfg, Store.INDEX), readonly=True)
    try:
        pids = [r[0] for r in index.execute("SELECT id FROM passage WHERE item_id = ?", (risky,))]
    finally:
        index.close()
    r = client.post("/v1/ask/summary", json={"question": "lantern", "passage_ids": pids})
    assert r.json()["withheld_reason"] == CHANGED
    # Word search still finds it: it is the owner's record (plan addition 3).
    found = client.get("/v1/search", params={"q": "flagged lantern"}).json()
    assert risky in [m["item"]["id"] for m in found["matches"]]


def test_question_text_never_recorded(
    client: TestClient,
    worker_stub: WorkerStub,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    marker = "zqquestion marker 5521 words"
    worker_stub.note("Made-up: something else entirely.")
    worker_stub.index()
    ask(client, marker)
    client.post("/v1/ask/summary", json={"question": marker, "passage_ids": [1]})
    client.get("/v1/search", params={"q": marker})
    for store in (Store.OPS, Store.AUDIT, Store.HOLDINGS):
        conn = open_db(db_path(worker_stub.cfg, store), readonly=True)
        try:
            assert not any("zqquestion" in line for line in conn.iterdump()), store
        finally:
            conn.close()
    out = capsys.readouterr()
    assert "zqquestion" not in out.out + out.err
    assert "zqquestion" not in caplog.text


def test_con_3_8_search_and_ask_need_a_session(anon: TestClient) -> None:
    assert anon.get("/v1/search", params={"q": "x"}).status_code == 401
    assert anon.post("/v1/ask", json={"question": "x"}).status_code == 401
    r = anon.post("/v1/ask/summary", json={"question": "x", "passage_ids": [1]})
    assert r.status_code == 401


def test_a_question_too_long_or_empty_is_refused(client: TestClient) -> None:
    assert client.post("/v1/ask", json={"question": "  "}).status_code == 422
    assert client.post("/v1/ask", json={"question": "a" * 2_001}).status_code == 422


def test_a_period_is_passed_to_the_worker(client: TestClient, worker_stub: WorkerStub) -> None:
    worker_stub.note(
        "Made-up: the kettle descaled in spring.",
        captured=datetime.now(UTC) - timedelta(days=90),
    )
    recent = worker_stub.note("Made-up: the kettle descaled last week.")
    worker_stub.index()
    worker_stub.choose = lambda ex: list(range(len(ex)))
    since = (datetime.now(UTC) - timedelta(days=30)).date().isoformat()
    body = ask(client, "kettle descaled", **{"from": since})
    assert [q["item"]["id"] for q in body["quotes"]] == [recent]


def test_deleting_an_item_tells_the_worker_to_forget_it(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    r = client.post("/v1/captures", data={"text": "Made-up: the bread bin is empty."})
    item = r.json()["id"]
    worker_stub.index()
    assert client.delete(f"/v1/items/{item}").status_code == 204
    index = open_db(db_path(worker_stub.cfg, Store.INDEX), readonly=True)
    try:
        for _ in range(50):
            if not index.execute("SELECT 1 FROM passage WHERE item_id = ?", (item,)).fetchone():
                break
            time.sleep(0.1)
        assert not index.execute("SELECT 1 FROM indexed_item WHERE item_id = ?", (item,)).fetchone()
    finally:
        index.close()


def test_deleting_a_locked_item_sends_nothing_to_the_worker(
    client: TestClient, worker_stub: WorkerStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[Any] = []

    def record(*a: Any, **k: Any) -> Any:
        sent.append(a)
        return {}

    monkeypatch.setattr(ask_client, "_send", record)
    r = client.post("/v1/captures", data={"text": "Made-up locked: x.", "locked": "true"})
    assert client.delete(f"/v1/items/{r.json()['id']}").status_code == 204
    assert sent == []


def test_status_names_the_state_of_search(client: TestClient, worker_stub: WorkerStub) -> None:
    assert client.get("/v1/status").json()["search"] == "catching up"
    worker_stub.note("Made-up: the green kettle sings.")
    worker_stub.index()
    assert client.get("/v1/status").json()["search"] == "words and meaning"
