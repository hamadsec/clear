"""The action-space gate (Phase 5 Task 3): proposed actions become actions by code.

Every text here is made up (FR-21.10).
"""

import json
import re
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

import clear.__main__ as cli
import clear.interpret.apply as apply_mod
from clear import loops
from clear.actions import gate, store
from clear.api.app import start_stores
from clear.audit import AuditLog
from clear.config import Config
from clear.db import open_db, write_tx
from clear.help.route import flag_word_list
from clear.layers import Actor
from clear.runs import last_run
from clear.stores import Store, db_path
from tests.unit.actions_helpers import (
    BILL,
    BILL_QUOTE,
    ERRAND,
    GATED,
    NOW,
    PASSPORT,
    TAX,
    TODAY,
    WAITING,
    WISH,
    G,
    act,
    bill_ops,
    date_fact,
    instruction,
    make_g,
    new_id,
)
from tests.unit.test_interpret_apply import Db
from tests.unit.test_interpret_apply import db as apply_db  # noqa: F401 - the fixture

ACTIONS_DIR = Path(gate.__file__).parent


@pytest.fixture
def g(apply_db: Db, tmp_path: Path) -> Iterator[G]:  # noqa: F811
    got = make_g(apply_db, tmp_path)
    yield got
    got.ops.close()


def passport(g: G, step: str = "renew the passport") -> str:
    return g.note(
        PASSPORT,
        act(
            "Renew the passport by 1.3.2027",
            action=step,
            due_on="2027-03-01",
            consequence="the trip is off",
        ),
    )


def gated(g: G) -> str:
    return g.note(GATED, act("Kun remontti on valmis, tilaa siivous", action="tilaa siivous"))


def waiting(g: G) -> str:
    return g.note(
        WAITING,
        act("Anna will send the contract", action=None, owed_by="other", other_party="Anna"),
    )


def wish(g: G) -> str:
    return g.note(WISH, act("I should learn to play the piano someday", action="learn the piano"))


def tax(g: G) -> str:
    return g.note(
        TAX,
        date_fact("30.4.2027", "2027-04-30"),
        act("Tax declaration due 30.4.2027", action="submit it", due_on="2027-04-30"),
    )


# --- entering the action space --------------------------------------------------------------


def test_fr_18_8_every_promoted_action_has_exactly_one_kind(g: G) -> None:
    for make in (passport, gated, waiting, wish, tax):
        make(g)
    g.note(BILL, *bill_ops())
    g.note(ERRAND, act("Buy milk and eggs", action="buy milk and eggs"))
    g.cycle()
    rows = g.actions()
    assert len(rows) == 7
    six = {"must_do", "good_for_me", "decide", "errand", "waiting_on", "just_know"}
    assert all(r["kind"] in six for r in rows)
    # One kind column, checked by the database: no second kind, no invented one.
    with pytest.raises(sqlite3.IntegrityError), write_tx(g.conn):
        g.conn.execute("UPDATE action SET kind = 'urgent' WHERE id = ?", (rows[0]["id"],))


def test_fr_18_2_derived_own_commitment_enters_as_a_proposal(g: G) -> None:
    item = passport(g)
    report = g.cycle()
    a = g.one(item)
    assert (a["state"], a["kind"], a["rule"], a["promoted_by"]) == (
        "proposed",
        "must_do",
        "must_do",
        None,
    )
    assert a["due_on"] == "2027-03-01" and a["next_state"] == "proposed"
    assert report.created == 1 and report.items == 1
    assert g.changes(item) == ["action.propose"]
    change = g.conn.execute(
        "SELECT mechanism, proposal_id, actor FROM change WHERE op = 'action.propose'"
    ).fetchone()
    assert change["mechanism"] == "code" and change["proposal_id"] == a["source_version"]
    assert change["actor"] == "worker"


def test_fr_18_3_dated_deadline_set_by_someone_else_enters_on_its_own(g: G) -> None:
    item = g.note(BILL, *bill_ops())
    # The same bill with the day only in its quote and no date fact: a proposal (addition 4).
    unbacked = g.note(BILL, bill_ops(action="maksa toinen lasku")[1])
    g.cycle()
    a = g.one(item)
    assert (a["state"], a["kind"], a["promoted_by"]) == ("open", "must_do", "external_rule")
    assert g.changes(item) == ["action.enter"]
    b = g.one(unbacked)
    assert b["due_on"] == "2027-01-15"
    assert (b["state"], b["promoted_by"]) == ("proposed", None)


def test_review_focus_3_flagged_item_never_enters_on_its_own(g: G) -> None:
    item = g.note(BILL, *bill_ops(), instruction("muistutusmaksu 5 €"))
    g.cycle()
    a = g.one(item)
    assert (a["state"], a["promoted_by"]) == ("proposed", None)


def test_fr_18_5_gated_wording_waits_on_its_item(g: G) -> None:
    item = gated(g)
    g.cycle()
    a = g.one(item)
    assert (a["state"], a["rule"]) == ("waiting_gate", "gated")
    assert json.loads(a["rule_words"]) == ["kun"]
    # Its kind is what it would be once it can start: an errand ("tilaa" is no errand word,
    # so the wish rule's kind: Good for me).
    assert a["kind"] in {"errand", "good_for_me"}
    assert store.next_to_work(g.conn, TODAY, None) is None


def test_fr_18_10_must_do_records_its_consequence(g: G) -> None:
    item = g.note(BILL, *bill_ops())
    g.cycle()
    view = store.get(g.conn, g.one(item)["id"], TODAY)
    assert view is not None
    assert view.kind == "must_do" and view.consequence == "muistutusmaksu 5 €"
    assert view.why.startswith("Rule ")
    assert view.quote == BILL_QUOTE and view.promoted == "by the date someone else set"


def test_fr_18_19_no_evidence_falls_back_to_the_kind_that_keeps_asking(g: G) -> None:
    item = tax(g)
    g.cycle()
    a = g.one(item)
    assert (a["kind"], a["rule"]) == ("must_do", "fallback")
    view = store.get(g.conn, a["id"], TODAY)
    assert view is not None and view.consequence == "the item does not say"


def test_fr_18_11_good_for_me_without_a_trigger_is_not_promoted(g: G) -> None:
    item = wish(g)
    g.cycle()
    a = g.one(item)
    assert (a["state"], a["rule"], a["kind"], a["promoted_by"]) == (
        "wish",
        "wish",
        "good_for_me",
        None,
    )
    assert store.next_to_work(g.conn, TODAY, None) is None
    assert store.today_view(g.conn, TODAY, notice_days=3).actions == []
    # Visible on its item.
    assert [v.id for v in store.for_item(g.conn, item, TODAY)] == [a["id"]]


def test_fr_18_13_waiting_on_records_who_and_since(g: G) -> None:
    item = waiting(g)
    g.cycle()
    view = store.get(g.conn, g.one(item)["id"], TODAY)
    assert view is not None
    assert (view.kind, view.other_party, view.since) == (
        "waiting_on",
        "Anna",
        "2026-12-01",
    )


def test_fr_18_4_same_obligation_in_two_items_is_one_action(g: G) -> None:
    first = g.note(BILL, *bill_ops())
    second = g.note("Muistutus: " + BILL, *bill_ops())
    g.cycle()
    assert len(g.actions()) == 1
    a = g.one(first)
    sources = g.conn.execute("SELECT action_id, item_id FROM action_source").fetchall()
    assert [(s["action_id"], s["item_id"]) for s in sources] == [(a["id"], second)]
    assert g.changes(second) == ["action.source"]
    g.cycle()  # idempotent: nothing new
    assert len(g.conn.execute("SELECT * FROM action_source").fetchall()) == 1


def test_fr_18_4_a_source_whose_action_goes_gets_its_own(g: G) -> None:
    first = g.note(BILL, *bill_ops())
    second = g.note("Muistutus: " + BILL, *bill_ops())
    g.cycle()
    # The first item's interpretation is undone: its action goes, the second item's stays.
    first_pid = g.conn.execute(
        "SELECT id FROM proposal WHERE item_id = ? AND status = 'applied' ORDER BY created_at",
        (first,),
    ).fetchone()[0]
    g.revert(first_pid)
    g.cycle()
    assert g.actions(first) == []
    assert g.one(second)["state"] == "open"
    assert g.conn.execute("SELECT count(*) FROM action_source").fetchone()[0] == 0


# --- the owner's decisions survive (Review Focus 2) -------------------------------------------


def test_fr_18_18_override_survives_rederivation(g: G) -> None:
    item = g.note(BILL, *bill_ops())
    g.cycle()
    a = g.one(item)
    g.decide(a["id"], "kind", kind="errand")
    # A reinterpretation: a new proposal with the same quote, now without a consequence.
    new = g.derive(
        item,
        BILL,
        date_fact("15.1.2027", "2027-01-15"),
        act(
            BILL_QUOTE, action="maksa lasku", due_on="2027-01-15", set_by_other=True, language="fi"
        ),
        again=True,
    )
    g.cycle()
    b = g.one(item)
    assert b["id"] == a["id"] and b["kind_override"] == "errand"
    assert b["source_version"] == new and b["rule"] == "fallback"
    assert store.effective_kind(b) == "errand"


def test_review_focus_2_gate_never_overwrites_an_owner_decision(g: G) -> None:
    items = [passport(g), tax(g), g.note(BILL, *bill_ops()), wish(g)]
    g.cycle()
    ids = [g.one(i)["id"] for i in items]
    g.decide(ids[0], "accept")
    g.decide(ids[1], "replace", next_action="ask the accountant", trigger="on Friday")
    g.decide(ids[2], "defer", until="2027-01-12")
    g.decide(ids[3], "done")
    before = {i: dict(g.one(i)) for i in items}
    # Everything is derived again (a reinterpret of each item) and the gate runs twice.
    g.derive(
        items[0],
        PASSPORT,
        act(
            "Renew the passport by 1.3.2027",
            action="book a passport photo",
            due_on="2027-03-01",
            consequence="the trip is off",
        ),
        again=True,
    )
    g.derive(items[1], TAX, act("Tax declaration due 30.4.2027", action="x"), again=True)
    g.derive(items[2], BILL, *bill_ops(action="maksa"), again=True)
    g.derive(items[3], WISH, act("I should learn to play the piano someday"), again=True)
    g.cycle()
    g.cycle()
    owner_columns = (
        "state", "promoted_by", "kind_override", "next_action", "trigger", "owner_trigger_on",
        "next_state", "deferred_to", "outcome", "reason", "closed_at", "notified_on",
    )  # fmt: skip
    for i in items:
        after = dict(g.one(i))
        assert {c: after[c] for c in owner_columns} == {c: before[i][c] for c in owner_columns}
    assert g.one(items[0])["state"] == "open" and g.one(items[3])["outcome"] == "done"


def test_fr_18_6_proposal_reverted_after_acceptance_leaves_with_reason(g: G) -> None:
    kept = passport(g)
    dropped = tax(g)
    g.cycle()
    accepted = g.one(kept)["id"]
    g.decide(accepted, "accept")
    for item in (kept, dropped):
        pid = g.conn.execute(
            "SELECT id FROM proposal WHERE item_id = ? AND status = 'applied'", (item,)
        ).fetchone()[0]
        g.revert(pid)
    report = g.cycle()
    a = g.one(kept)
    assert (a["id"], a["state"], a["outcome"]) == (accepted, "left", None)
    assert a["reason"] == gate.LEFT_REASON and a["proposed_action_id"] is None
    assert g.actions(dropped) == []  # only ever a proposal: nothing of the owner's is lost
    assert report.left == 1 and report.withdrawn == 1
    assert g.changes(kept)[-1] == "action.leave"
    assert g.changes(dropped)[-1] == "action.withdraw"


def test_fr_8_3_retract_removes_actions_and_sources(g: G) -> None:
    first = g.note(BILL, *bill_ops())
    second = g.note("Muistutus: " + BILL, *bill_ops())
    g.cycle()
    assert g.db.store.retract(second, Actor("owner", "owner"))
    assert g.conn.execute("SELECT count(*) FROM action_source").fetchone()[0] == 0
    assert g.db.store.retract(first, Actor("owner", "owner"))
    assert g.conn.execute("SELECT count(*) FROM action").fetchone()[0] == 0
    # Nothing of either is left behind in any table that names an item.
    for (table,) in g.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
        cols = [c[1] for c in g.conn.execute(f"PRAGMA table_info({table})")]
        if "item_id" in cols and table != "change":
            n = g.conn.execute(
                f"SELECT count(*) FROM {table} WHERE item_id IN (?, ?)",  # noqa: S608
                (first, second),
            ).fetchone()[0]
            assert n == 0, table


def test_fr_8_3_retracting_the_item_an_action_rests_on_gives_its_source_its_own(g: G) -> None:
    first = g.note(BILL, *bill_ops())
    second = g.note("Muistutus: " + BILL, *bill_ops())
    g.cycle()
    assert g.db.store.retract(first, Actor("owner", "owner"))
    g.cycle()
    assert g.one(second)["state"] == "open"


def test_fr_16_8_risk_raised_later_withholds_every_action(g: G) -> None:
    item = g.note(BILL, *bill_ops(), act("muistutusmaksu 5 €", action="soita laskuttajalle"))
    g.cycle()
    assert len(g.actions(item)) == 2
    with write_tx(g.conn):
        flag_word_list(g.conn, item)
    report = g.cycle()
    assert {a["state"] for a in g.actions(item)} == {"withheld"}
    assert report.withdrawn == 2
    assert store.today_view(g.conn, TODAY, notice_days=30).actions == []
    assert store.next_to_work(g.conn, TODAY, None) is None
    cal = store.calendar(g.conn, TODAY, TODAY.replace(day=31), TODAY)
    assert cal.days == [] and cal.undated is None
    assert g.changes(item)[-2:] == ["action.withhold", "action.withhold"]


def test_locked_items_never_gated(g: G) -> None:
    """A locked row planted in holdings, with a proposal and a proposed action, as if it had
    got there: the gate never selects it (the layer filter and `layer != 'locked'`)."""
    item = g.db.item(PASSPORT, layer="locked")
    pid = new_id()
    with write_tx(g.conn):
        g.conn.execute(
            "INSERT INTO proposal (id, item_id, vocabulary, model, created_at, status, body) "
            "VALUES (?, ?, 'derive/2', 'made-up', '2027-01-05T08:00:00.000000Z', 'applied', '{}')",
            (pid, item),
        )
        g.conn.execute(
            "INSERT INTO proposed_action (id, item_id, proposal_id, span_start, span_end, action, "
            "due_on, consequence, owed_by, set_by_other, gated, confidence, model, derived_at) "
            "VALUES (?, ?, ?, 0, 10, 'renew', '2027-03-01', 'x', 'me', 1, 0, 0.9, 'm', 'now')",
            (new_id(), item, pid),
        )
        g.conn.execute(
            "INSERT INTO interpret_state (item_id, status, updated_at) "
            "VALUES (?, 'done', '2027-01-05T08:00:00.000000Z')",
            (item,),
        )
    assert g.cycle().items == 0
    assert gate.recheck_all(g.conn, g.ops, g.db.audit, NOW, "UTC").items == 0
    assert g.actions() == []


def test_actions_code_never_names_the_locked_store() -> None:
    forbidden = re.compile(
        r"Store\.LOCKED|locked\.db|artifacts-locked|data/locked|Store\(\s*['\"]locked"
    )
    files = sorted(ACTIONS_DIR.glob("*.py"))
    assert {p.name for p in files} >= {"__init__.py", "rules.py", "words.py", "gate.py", "store.py"}
    assert [p.name for p in files if forbidden.search(p.read_text(encoding="utf-8"))] == []


def test_actions_read_facts_only_through_current_facts() -> None:
    """The guard test (test_i3_only_apply_reads_the_interpretation_tables_directly) walks every
    module; this pins that the actions package is among them and clean."""
    pattern = re.compile(r"\b(FROM|JOIN)\s+(fact|reading|proposed_action)\b", re.IGNORECASE)
    files = sorted(ACTIONS_DIR.glob("*.py"))
    assert files
    assert [p.name for p in files if pattern.search(p.read_text(encoding="utf-8"))] == []
    gate_src = (ACTIONS_DIR / "gate.py").read_text(encoding="utf-8")
    assert "current_facts" in gate_src and "current_action_proposals" in gate_src


def test_nfr_9_3_gate_reads_only_changed_items(g: G, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = []
    for n in range(1000):
        rows.append((new_id(), f"Made-up note {n}: remember nothing in particular."))
    with write_tx(g.conn):
        for item_id, text in rows:
            g.conn.execute(
                "INSERT INTO item (id, form, layer, layer_basis, origin, actor, captured_at, "
                "recorded_at) VALUES (?, 'text', 'own', 'b', 'owner', 'owner', "
                "'2026-12-01T10:00:00Z', '2026-12-01T10:00:05Z')",
                (item_id,),
            )
            g.conn.execute(
                "INSERT INTO original (item_id, text, media_type, byte_size) "
                "VALUES (?, ?, 'text/plain', ?)",
                (item_id, text, len(text)),
            )
            g.conn.execute(
                "INSERT INTO proposal (id, item_id, vocabulary, model, created_at, status, body) "
                "VALUES (?, ?, 'derive/2', 'm', '2026-12-01T08:00:00.000000Z', 'applied', '{}')",
                (new_id(), item_id),
            )
    first = g.cycle(limit=2000)
    assert first.items == 1000
    reads = {"n": 0}
    real = apply_mod.current_action_proposals

    def counted(conn: sqlite3.Connection, item_id: str) -> list[sqlite3.Row]:
        reads["n"] += 1
        return real(conn, item_id)

    monkeypatch.setattr(gate, "current_action_proposals", counted)
    assert g.cycle(limit=2000).items == 0
    assert reads["n"] == 0
    assert gate.gate_status(g.conn, g.ops) == "up_to_date"
    item = passport(g)
    assert gate.gate_status(g.conn, g.ops) == "catching_up"
    report = g.cycle()
    assert report.items == 1 and reads["n"] == 1
    assert g.one(item)["state"] == "proposed"


def test_gate_cycle_takes_at_most_limit_items_and_continues(g: G) -> None:
    items = [passport(g, f"made-up step {n}") for n in range(5)]
    assert g.cycle(limit=2).items == 2
    assert g.cycle(limit=2).items == 2
    assert g.cycle(limit=2).items == 1
    assert g.cycle(limit=2).items == 0
    assert all(len(g.actions(i)) == 1 for i in items)


def test_recheck_is_idempotent_and_writes_no_change(g: G) -> None:
    item = g.note(BILL, *bill_ops())
    g.cycle()
    before = g.changes(item)
    report = gate.recheck_all(g.conn, g.ops, g.db.audit, NOW, "UTC")
    assert report.items == 1 and report.created == report.updated == 0
    assert g.changes(item) == before


def test_rederivation_that_changes_the_kind_records_it(g: G) -> None:
    item = g.note(BILL, *bill_ops())
    g.cycle()
    g.derive(
        item,
        BILL,
        date_fact("15.1.2027", "2027-01-15"),
        act(BILL_QUOTE, action="maksa", due_on="2027-01-15", set_by_other=True, language="fi"),
        again=True,
    )
    report = g.cycle()
    a = g.one(item)
    assert (a["rule"], a["state"], a["version"]) == ("fallback", "open", 1)
    assert report.updated == 1 and g.changes(item)[-1] == "action.update"


# --- the loop and the commands --------------------------------------------------------------


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    c = replace(Config(), data_root=tmp_path / "data", timezone="Europe/Helsinki", cycle_seconds=5)
    start_stores(c)
    monkeypatch.setattr(cli, "load_config", lambda: c)
    return c


def _installed(cfg: Config) -> tuple[sqlite3.Connection, sqlite3.Connection, AuditLog]:
    holdings = open_db(db_path(cfg, Store.HOLDINGS))
    ops = open_db(db_path(cfg, Store.OPS))
    audit = AuditLog(open_db(db_path(cfg, Store.AUDIT)), "worker")
    return holdings, ops, audit


def test_loop_gate_step_records_counts_only(cfg: Config, tmp_path: Path) -> None:
    holdings, ops, audit = _installed(cfg)
    try:
        from clear.artifacts import ArtifactStore
        from clear.items import ItemStore
        from clear.stores import artifact_root

        d = Db(
            holdings,
            audit.conn,
            ItemStore(holdings, ArtifactStore(artifact_root(cfg, Store.HOLDINGS))),
        )
        g = G(d, ops)
        item = g.note(BILL, *bill_ops())
        loops._gate_safely(cfg, holdings, ops, audit, stop=threading.Event())
        assert g.one(item)["state"] == "open"
        run = last_run(ops, "worker", "actions")
        assert run is not None and run["result"] == "ok"
        detail = json.loads(run["detail"])
        assert set(detail) <= {"items", "created", "updated", "withdrawn", "left", "late"}
        assert all(isinstance(v, int) for v in detail.values())
        assert BILL_QUOTE not in run["detail"]
        # An idle cycle records no run.
        loops._gate_safely(cfg, holdings, ops, audit, stop=threading.Event())
        assert last_run(ops, "worker", "actions")["id"] == run["id"]  # type: ignore[index]
        # The daily recheck ran once for the local day.
        assert ops.execute("SELECT value FROM setting WHERE key = 'actions.rechecked'").fetchone()
    finally:
        holdings.close()
        ops.close()
        audit.conn.close()


def test_cli_actions_status_and_recheck(cfg: Config, capsys: pytest.CaptureFixture[str]) -> None:
    holdings, ops, audit = _installed(cfg)
    try:
        assert cli.main(["actions", "status"]) == 0
        out = capsys.readouterr().out
        assert "Actions: up to date" in out
        assert not re.search(r"\d+ (action|item)", out)  # no counts (FR-20.34)
        assert cli.main(["actions", "recheck"]) == 0
        out = capsys.readouterr().out
        assert "checked again" in out and not re.search(r"\d", out)
    finally:
        holdings.close()
        ops.close()
        audit.conn.close()


# --- phase review fix wave: I1, I2, I3, M4 ----------------------------------------------------


@pytest.mark.parametrize(
    ("op", "extra"), [("done", {}), ("drop", {"reason": "made-up"}), ("reject", {})]
)
def test_review_focus_2_duplicate_of_a_done_action_stays_done(
    g: G, op: str, extra: dict[str, str]
) -> None:
    """Review I1: the owner closes the main action; the other item holding the same obligation
    stays its source and never gets an action of its own back."""
    first = g.note(BILL, *bill_ops())
    second = g.note("Muistutus: " + BILL, *bill_ops())
    g.cycle()
    main = g.one(first)["id"]
    g.decide(main, op, TODAY, **extra)
    g.cycle()
    gate.recheck_all(g.conn, g.ops, g.db.audit, NOW, "UTC")
    assert g.actions(second) == []
    sources = g.conn.execute("SELECT action_id, item_id FROM action_source").fetchall()
    assert [(s["action_id"], s["item_id"]) for s in sources] == [(main, second)]
    assert store.today_view(g.conn, TODAY, notice_days=30).actions == []
    assert store.next_to_work(g.conn, TODAY, None) is None


def _notified(g: G, action_id: str) -> None:
    with write_tx(g.conn):
        g.conn.execute("UPDATE action SET notified_on = '2027-01-04' WHERE id = ?", (action_id,))


@pytest.mark.parametrize(
    "new_quote",
    [
        "eräpäivä 15.1.2027, muistutusmaksu 5 €",  # overlaps the old words
        "muistutusmaksu 5 €",  # other words, the same due day
    ],
)
def test_review_focus_2_rederivation_with_other_words_keeps_the_decision(
    g: G, new_quote: str
) -> None:
    """Review I2: a reinterpretation that quotes the same obligation in other words takes over
    the old row: the owner's outcome, kind, step and notified day carry over, no new row."""
    done = g.note(BILL, *bill_ops())
    replaced = g.note(PASSPORT, act(
        "Renew the passport by 1.3.2027", action="renew the passport", due_on="2027-03-01",
        consequence="the trip is off",
    ))  # fmt: skip
    g.cycle()
    a, b = g.one(done), g.one(replaced)
    _notified(g, a["id"])
    g.decide(a["id"], "kind", kind="errand")
    g.decide(a["id"], "done")
    g.decide(b["id"], "replace", next_action="book a photo booth", trigger="on Friday")
    before = dict(g.one(done)), dict(g.one(replaced))
    g.derive(done, BILL, date_fact("15.1.2027", "2027-01-15"), act(
        new_quote, action="maksa lasku", due_on="2027-01-15", consequence="muistutusmaksu 5 €",
        set_by_other=True, language="fi",
    ), again=True)  # fmt: skip
    g.derive(replaced, PASSPORT, act(
        "passport by 1.3.2027, or the trip is off", action="renew it", due_on="2027-03-01",
        consequence="the trip is off",
    ), again=True)  # fmt: skip
    g.cycle()
    gate.recheck_all(g.conn, g.ops, g.db.audit, NOW, "UTC")
    owner = (
        "id", "state", "outcome", "kind_override", "next_action", "trigger", "next_state",
        "notified_on", "promoted_by", "closed_at", "reason",
    )  # fmt: skip
    for item, old in zip((done, replaced), before, strict=True):
        new = g.one(item)
        assert {c: new[c] for c in owner} == {c: old[c] for c in owner}
        assert new["key"] != old["key"] and new["proposed_action_id"] != old["proposed_action_id"]
    assert "action.leave" not in g.changes(done)
    assert store.today_view(g.conn, date(2027, 1, 13), notice_days=3).actions == []


def test_fr_18_3_a_past_deadline_enters_as_a_proposal_not_late(g: G) -> None:
    """Review I3: an old bill (its due day already past when the gate first sees it) waits for
    the owner as a proposal; it is never Late and does not fill Today."""
    old = g.note(
        "Lasku, eräpäivä 20.12.2026, muistutusmaksu 5 €.",
        date_fact("20.12.2026", "2026-12-20"),
        act("Lasku, eräpäivä 20.12.2026", action="maksa vanha lasku", due_on="2026-12-20",
            consequence="muistutusmaksu 5 €", set_by_other=True, language="fi"),
    )  # fmt: skip
    report = g.cycle()
    a = g.one(old)
    assert (a["state"], a["promoted_by"]) == ("proposed", None)
    assert report.late == 0 and not store.is_late(a, TODAY)
    assert store.today_view(g.conn, TODAY, notice_days=3).actions == []
    # Seen on its day, it enters on its own, and stays open and late once the day has passed.
    timely = g.note(BILL, *bill_ops())
    g.cycle(now=datetime(2027, 1, 14, 9, 0, tzinfo=UTC))
    gate.recheck_all(g.conn, g.ops, g.db.audit, NOW.replace(day=20), "UTC")
    b = g.one(timely)
    assert (b["state"], b["promoted_by"]) == ("open", "external_rule")
    assert store.is_late(b, date(2027, 1, 20))


def test_review_m4_an_accepted_external_action_returns_open(g: G) -> None:
    item = g.note(BILL, *bill_ops())
    g.cycle()
    a = g.one(item)
    g.decide(a["id"], "accept")
    pid = g.conn.execute(
        "SELECT id FROM proposal WHERE item_id = ? AND status = 'applied'", (item,)
    ).fetchone()[0]
    g.revert(pid)
    g.cycle()
    assert g.one(item)["state"] == "left"
    g.derive(item, BILL, *bill_ops(), again=True)
    g.cycle()
    assert (g.one(item)["state"], g.one(item)["next_state"]) == ("open", "accepted")


# --- re-review I4: matching across all pairs, tier by tier -----------------------------------

PAIR = "Lomake ja lasku, molemmat 20.1.2027. Maksa lasku. Palauta lomake."


def _pair_ops(pay: str, form: str, *, form_first: bool = False) -> list[dict[str, Any]]:
    pay_op = act(pay, action="pay the invoice", due_on="2027-01-20", set_by_other=True)
    form_op = act(form, action="return the signed form", due_on="2027-01-20", set_by_other=True)
    fact = date_fact("20.1.2027", "2027-01-20")
    return [fact, form_op, pay_op] if form_first else [fact, pay_op, form_op]


# Both orders: whichever order the old rows come in, one of them would pair the first new
# action with the wrong old row under a first-come match.
@pytest.mark.parametrize("form_first", [True, False])
def test_review_i4_two_actions_on_one_day_reworded_in_reverse_keep_their_own_decisions(
    g: G, form_first: bool
) -> None:
    item = g.note(PAIR, *_pair_ops("Maksa lasku", "Palauta lomake"))
    g.cycle()
    by_step = {g.one_view(r["id"]).title: r for r in g.actions(item)}
    pay, form = by_step["pay the invoice"], by_step["return the signed form"]
    g.decide(pay["id"], "done")
    g.decide(form["id"], "replace", next_action="post the form on Monday")
    # Reworded, and the form now comes first in the text.
    g.derive(item, PAIR, *_pair_ops("ja lasku", "Lomake", form_first=form_first), again=True)
    g.cycle()
    rows = {r["id"]: r for r in g.actions(item)}
    assert set(rows) == {pay["id"], form["id"]}
    # Each row rests on its own obligation's new proposal, with its own decision.
    assert _step(g, rows[pay["id"]]) == "pay the invoice"
    assert _step(g, rows[form["id"]]) == "return the signed form"
    assert (rows[pay["id"]]["outcome"], rows[pay["id"]]["next_action"]) == ("done", None)
    assert rows[form["id"]]["outcome"] is None
    assert rows[form["id"]]["next_action"] == "post the form on Monday"


def test_review_i4_a_new_action_on_the_same_day_gets_its_own_row_and_done_stays_done(
    g: G,
) -> None:
    text = "Tuo kuitti. Lasku 20.1.2027. Maksa lasku."
    fact = date_fact("20.1.2027", "2027-01-20")
    item = g.note(text, fact, act("Maksa lasku", action="pay the invoice", due_on="2027-01-20"))
    g.cycle()
    done = g.one(item)
    g.decide(done["id"], "done")
    g.derive(
        item,
        text,
        fact,
        act("Tuo kuitti", action="bring the receipt", due_on="2027-01-20"),
        act("Lasku 20.1.2027", action="pay the invoice", due_on="2027-01-20"),
        again=True,
    )
    g.cycle()
    rows = g.actions(item)
    assert len(rows) == 2
    kept = next(r for r in rows if r["id"] == done["id"])
    new = next(r for r in rows if r["id"] != done["id"])
    assert (kept["state"], kept["outcome"]) == ("closed", "done")
    assert g.one_view(new["id"]).title == "bring the receipt"
    assert new["state"] == "proposed" and new["outcome"] is None


@pytest.mark.parametrize("form_first", [True, False])
def test_review_i4_a_photo_read_again_matches_by_its_words(g: G, form_first: bool) -> None:
    """A reinterpreted photo gets a new reading: the reading ids differ and the steps are
    worded anew, so only the quotes' words can tell the two actions apart."""
    first = "Lasku 84,20 €. Eräpäivä 20.1.2027. Maksa lasku. Palauta allekirjoitettu lomake."
    pay_line, form_line = "Maksa lasku netissä.", "Palauta allekirjoitettu lomake postissa."
    # The new reading in either order: the form may come first this time.
    lines = [form_line, pay_line] if form_first else [pay_line, form_line]
    again = "LASKU 84,20 €\nEräpäivä 20.1.2027\n" + "\n".join(lines)
    item = g.db.image()
    rid = _reading(g, item, first)
    fact = date_fact("20.1.2027", "2027-01-20")
    g.derive(item, first, fact,
             act("Maksa lasku", action="maksa lasku", due_on="2027-01-20"),
             act("Palauta allekirjoitettu lomake", action="palauta lomake", due_on="2027-01-20"),
             reading_id=rid)  # fmt: skip
    g.cycle()
    by_step = {g.one_view(r["id"]).title: r for r in g.actions(item)}
    pay, form = by_step["maksa lasku"], by_step["palauta lomake"]
    g.decide(pay["id"], "done")
    g.decide(form["id"], "replace", next_action="vie lomake postiin")
    rid2 = _reading(g, item, again)
    assert rid2 != rid
    new_form = act("Palauta allekirjoitettu lomake postissa", action="lähetä lomake",
                   due_on="2027-01-20")  # fmt: skip
    new_pay = act("Maksa lasku netissä", action="maksa", due_on="2027-01-20")
    g.derive(item, again, fact, new_form, new_pay, reading_id=rid2, again=True)
    g.cycle()
    rows = {r["id"]: r for r in g.actions(item)}
    assert set(rows) == {pay["id"], form["id"]}
    assert _step(g, rows[pay["id"]]) == "maksa"
    assert _step(g, rows[form["id"]]) == "lähetä lomake"
    assert rows[pay["id"]]["outcome"] == "done"
    assert rows[form["id"]]["next_action"] == "vie lomake postiin"
    assert rows[form["id"]]["outcome"] is None


def _reading(g: G, item: str, text: str) -> str:
    rid = apply_mod.record_reading(
        g.conn, g.db.audit, item_id=item, kind="image-text", mechanism="judgement", text=text,
        model="made-up", provider="made-up", confidence=0.9, language="fi", pages=1,
    )  # fmt: skip
    assert rid is not None
    return rid


def _step(g: G, row: sqlite3.Row) -> str | None:
    """The proposed step of the current proposal the row rests on."""
    for pa in apply_mod.current_action_proposals(g.conn, row["item_id"]):
        if pa["id"] == row["proposed_action_id"]:
            return str(pa["action"])
    return None


def test_review_i5_the_closed_day_safeguard_holds_on_every_pass(g: G) -> None:
    """Review I5: an ambiguous re-derivation (two actions on one day, both worded anew) detaches
    the Done row and makes the new ones proposals; the passes after it, the daily recheck
    among them, keep them proposals and keep the Done row closed with its true state."""
    text = "Lasku ja lomake 20.1.2027. Hoida lasku. Hoida lomake."
    fact = date_fact("20.1.2027", "2027-01-20")

    def pair(a: str, b: str, step_a: str, step_b: str) -> list[dict[str, Any]]:
        return [
            fact,
            act(a, action=step_a, due_on="2027-01-20", set_by_other=True),
            act(b, action=step_b, due_on="2027-01-20", set_by_other=True),
        ]

    item = g.note(text, *pair("Hoida lasku", "Hoida lomake", "settle the invoice", "send the form"))
    g.cycle()
    done = next(r for r in g.actions(item) if _step(g, r) == "settle the invoice")
    g.decide(done["id"], "done")
    g.derive(
        item,
        text,
        *pair("Lasku ja", "lomake 20.1.2027", "clear the amount", "post the paper"),
        again=True,
    )
    g.cycle()
    gate.recheck_all(g.conn, g.ops, g.db.audit, NOW.replace(day=6), "UTC")
    g.cycle()
    rows = g.actions(item)
    kept = next(r for r in rows if r["id"] == done["id"])
    assert (kept["state"], kept["outcome"], kept["reason"]) == ("closed", "done", None)
    new = [r for r in rows if r["id"] != done["id"]]
    assert len(new) == 2 and {r["state"] for r in new} == {"proposed"}
    assert all(r["promoted_by"] is None for r in new)
    assert "action.leave" not in g.changes(item)


def test_review_minor_a_short_quote_inside_a_long_one_is_not_the_same_words() -> None:
    o = {"reading_id": None, "span_start": 0, "span_end": 18, "quote": "eräpäivä 15.1.2027"}
    pa = {"reading_id": "r2", "span_start": 0, "span_end": 60}
    long_new = "eräpäivä 15.1.2027, ja palauta allekirjoitettu lomake postissa"
    assert not gate._same_words(o, pa, long_new)  # type: ignore[arg-type]
    assert gate._same_words(o, pa, "Eräpäivä 15.1.2027 netissä")  # type: ignore[arg-type]
