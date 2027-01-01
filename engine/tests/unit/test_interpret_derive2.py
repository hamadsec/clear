"""Next actions in the derive vocabulary, `derive/2` (Phase 5 Task 2).

A model proposes the next physical step of a promise in the content, anchored to a quote code
finds; code checks its dates and keeps a due date only when a date fact or the quote itself
holds that day. Every text here is made up (FR-21.10).
"""

import json
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from clear.db import write_tx
from clear.help.route import flag_word_list
from clear.interpret import estimate as est
from clear.interpret import prompts
from clear.interpret.apply import (
    current_action_proposals,
    current_facts,
    current_readings,
    revert_proposal,
)
from clear.interpret.points import OutsideVocabulary, parse_proposal
from clear.interpret.queue import queue_for_actions, select_for_actions
from clear.interpret.schemas import (
    ACCEPTED_VOCABULARIES,
    MAX_ACTIONS_PER_PROPOSAL,
    OP_NAMES,
    OWN_FIELDS_ACTION,
    VOCABULARY,
    DeriveProposal,
    ProposeAction,
    derive_wire_schema,
)
from tests.unit.interpret_helpers import (
    KNOWN,
    READ_TEXT,
    chat_reply,
    proposal2,
    user_text,
    wire_action,
    wire_fact,
)
from tests.unit.test_interpret_apply import Db, fact, risk
from tests.unit.test_interpret_apply import db as apply_db  # noqa: F401 - the fixture
from tests.unit.test_interpret_loop import Run
from tests.unit.test_interpret_loop import run as loop_run  # noqa: F401 - the fixture

NOTE2 = (
    "Sähkölasku 84,20 €, eräpäivä 15.1.2027. "
    "Call Aino Virtanen about the flat on 1.3.2027. "
    "I felt calm by the lake."
)
BILL = "eräpäivä 15.1.2027"
CALL = "Call Aino Virtanen about the flat"


@pytest.fixture
def db(apply_db: Db) -> Iterator[Db]:  # noqa: F811
    yield apply_db


@pytest.fixture
def run(loop_run: Run) -> Iterator[Run]:  # noqa: F811
    yield loop_run


def act(quote: str, **kw: Any) -> dict[str, Any]:
    return {
        "op": "propose_action",
        "quote": quote,
        "action": "pay the made-up bill",
        "owed_by": "me",
        "set_by_other": False,
        "gated": False,
        "confidence": 0.8,
        "language": "en",
    } | kw


def p2(*ops: dict[str, Any]) -> DeriveProposal:
    return parse_proposal({"vocabulary": "derive/2", "language": "en", "operations": list(ops)})


def actions(db: Db, item_id: str) -> list[Any]:
    return current_action_proposals(db.conn, item_id)


def reason(db: Db, proposal_id: str) -> str | None:
    row = db.conn.execute("SELECT reason FROM proposal WHERE id = ?", (proposal_id,)).fetchone()
    return None if row[0] is None else str(row[0])


# --- the vocabulary --------------------------------------------------------------------------


def test_derive2_reply_parses_and_derive1_still_reads() -> None:
    assert VOCABULARY == "derive/2"
    assert ACCEPTED_VOCABULARIES == ("derive/1", "derive/2")
    assert OP_NAMES == ("add_fact", "flag_instruction_attempt", "flag_risk", "propose_action")
    assert MAX_ACTIONS_PER_PROPOSAL == 20
    assert "owed_by" not in OWN_FIELDS_ACTION and "due_on" in OWN_FIELDS_ACTION
    got = p2(fact("Aino Virtanen"), act(BILL, options=["pay now", "pay later"]))
    assert got.vocabulary == "derive/2"
    assert isinstance(got.operations[1], ProposeAction)
    assert got.operations[1].options == ["pay now", "pay later"]
    old = parse_proposal(
        {"vocabulary": "derive/1", "language": "en", "operations": [fact("Aino Virtanen")]}
    )
    assert old.vocabulary == "derive/1"
    # derive/1 never held propose_action: a derive/1 reply with one is outside it.
    with pytest.raises(OutsideVocabulary):
        parse_proposal({"vocabulary": "derive/1", "language": "en", "operations": [act(BILL)]})
    # The wire: the op and every action field, a null where unused; a flag drops them all.
    ops = derive_wire_schema()["properties"]["operations"]["items"]
    assert "propose_action" in ops["properties"]["op"]["enum"]
    assert ops["properties"]["options"]["type"] == ["array", "null"]
    assert ops["properties"]["owed_by"]["enum"] == ["me", "other", None]
    wire = proposal2(wire_fact(quote="Aino Virtanen", type="person"), wire_action(quote=BILL))
    assert [o.op for o in parse_proposal(wire).operations] == ["add_fact", "propose_action"]
    assert "Answer with JSON only, vocabulary derive/2." in prompts.DERIVE_PROMPT
    assert "A reflection, a feeling or an idea is not a task" in prompts.DERIVE_PROMPT
    assert prompts.DERIVE_VERSION == "derive-2027-01-01"


def test_con_5_10_unknown_op_or_key_refuses_the_whole_reply() -> None:
    for bad in (
        act(BILL) | {"execute": "now"},  # a key not in derive/2
        act(BILL, op="propose_task"),  # an op not in derive/2
        {k: v for k, v in act(BILL).items() if k != "owed_by"},  # not an own field: whole
        act(BILL, owed_by="everyone"),
        act(BILL, gated="yes"),
        act("", due_on="2027-01-15"),  # an empty quote (drop_quote)
    ):
        with pytest.raises(OutsideVocabulary):
            p2(fact("Aino Virtanen"), bad)


def test_bad_action_field_drops_that_action_alone(db: Db) -> None:
    for bad, why in (
        (act(BILL, due_on="2027-02-30"), "an action's due_on is not a real day"),
        (act(BILL, options=["only one"]), "an action's options are not 2 to 5 short texts"),
        (act(BILL, options=["a", "  "]), "an action's options are not 2 to 5 short texts"),
        (act(BILL, confidence=7), "an action's confidence is missing or not a number"),
        (act(BILL, due_on="2032-06-01"), "more than 5 years from the capture time"),
        (act(BILL, trigger_on="2020-01-01"), "more than 5 years from the capture time"),
        (act(BILL, due_on="2027-01-15", ends_on="2027-01-14"), "ends_on is before its due_on"),
        (act(BILL, ends_on="2027-01-15"), "an action's ends_on needs a due_on"),
        (act(BILL, action="x" * 201), "an action's action is not text or is longer than"),
    ):
        item = db.item(NOTE2)
        got, pid = db.apply(item, p2(fact("Aino Virtanen"), bad), source=NOTE2)
        assert got == "applied", why
        assert [f["value"] for f in db.facts(item)] == ["Aino Virtanen"], why
        assert actions(db, item) == [], why
        said = reason(db, pid)
        assert said is not None and said.startswith("1 action was left out"), (why, said)
        assert why in said, (why, said)
    # Only an action left out, nothing else proposed: the model tried and failed (0.3.2).
    item = db.item(NOTE2)
    got, _ = db.apply(item, p2(act(BILL, due_on="2027-02-30")), source=NOTE2)
    assert got == "rejected"


def test_action_quote_not_found_refuses_as_for_facts(db: Db) -> None:
    for bad in (act("pay zq-outside now"), act("pay zq-outside now", confidence=7)):
        item = db.item(NOTE2)
        got, pid = db.apply(item, p2(fact("Aino Virtanen"), bad), source=NOTE2)
        assert got == "rejected"
        assert db.facts(item) == [] and actions(db, item) == []
        said = reason(db, pid)
        assert said is not None and "quote not found in the content" in said
        assert "zq-outside" not in said


def test_more_than_the_maximum_of_actions_refuses_the_whole_reply(db: Db) -> None:
    item = db.item(NOTE2)
    many = [act(BILL, action=f"step {n}") for n in range(MAX_ACTIONS_PER_PROPOSAL + 1)]
    got, pid = db.apply(item, p2(fact("Aino Virtanen"), *many), source=NOTE2)
    assert got == "rejected" and actions(db, item) == []
    assert reason(db, pid) == f"more than {MAX_ACTIONS_PER_PROPOSAL} actions"


def test_an_action_is_stored_with_its_item_span_and_model(db: Db) -> None:
    item = db.item(NOTE2)
    a = act(
        CALL,
        action="phone Aino",
        trigger="after work",
        consequence="the flat goes to someone else",
        owed_by="other",
        other_party="Aino Virtanen",
        set_by_other=True,
        gated=True,
        options=["the flat by the lake", "the flat in town"],
        confidence=0.6,
        language="en",
    )
    got, pid = db.apply(item, p2(a), source=NOTE2)
    assert got == "applied"
    (row,) = actions(db, item)
    assert NOTE2[row["span_start"] : row["span_end"]] == CALL
    assert (row["item_id"], row["proposal_id"], row["reading_id"]) == (item, pid, None)
    assert (row["action"], row["trigger"], row["consequence"]) == (
        "phone Aino",
        "after work",
        "the flat goes to someone else",
    )
    assert (row["owed_by"], row["other_party"], row["set_by_other"], row["gated"]) == (
        "other",
        "Aino Virtanen",
        1,
        1,
    )
    assert json.loads(row["options"]) == ["the flat by the lake", "the flat in town"]
    assert row["confidence"] == pytest.approx(0.6)
    assert (row["language"], row["model"]) == ("en", "z-ai/glm-5.3-flash")
    assert row["derived_at"].endswith("Z")
    # No date was proposed; a null action means nothing for the owner to do.
    item2 = db.item(NOTE2)
    db.apply(item2, p2(act(CALL, action=None, owed_by="other")), source=NOTE2)
    (row2,) = actions(db, item2)
    assert row2["action"] is None and row2["due_on"] is None


# --- the due-date rule (plan addition 2) ------------------------------------------------------


def test_due_date_without_a_date_fact_or_quote_is_dropped(db: Db) -> None:
    item = db.item(NOTE2)
    a = act(CALL, due_on="2027-03-01", ends_on="2027-03-02", trigger_on="2027-02-27")
    assert db.apply(item, p2(a), source=NOTE2)[0] == "applied"
    (row,) = actions(db, item)
    assert (row["due_on"], row["ends_on"], row["trigger_on"]) == (None, None, None)
    # A date fact of the same proposal holds the day: kept. trigger_on has none: dropped.
    item = db.item(NOTE2)
    day = fact("1.3.2027", type="date", iso_date="2027-03-01")
    assert db.apply(item, p2(day, a), source=NOTE2)[0] == "applied"
    (row,) = actions(db, item)
    assert (row["due_on"], row["ends_on"], row["trigger_on"]) == ("2027-03-01", None, None)
    # A current date fact of the item, from an earlier proposal still applied: kept too.
    item = db.item(NOTE2)
    db.apply(item, p2(day), source=NOTE2)
    db.apply(item, p2(act(CALL, due_on="2027-03-01")), source=NOTE2)
    assert [r["due_on"] for r in actions(db, item)] == ["2027-03-01"]
    # ... but not one of a superseded proposal.
    item = db.item(NOTE2)
    db.apply(item, p2(day), source=NOTE2)
    db.apply(item, p2(act(CALL, due_on="2027-03-01")), source=NOTE2, supersede_before=True)
    assert [r["due_on"] for r in actions(db, item)] == [None]


def test_due_date_from_a_finnish_quote_is_kept(db: Db) -> None:
    item = db.item(NOTE2)
    assert db.apply(item, p2(act(BILL, due_on="2027-01-15")), source=NOTE2)[0] == "applied"
    assert [r["due_on"] for r in actions(db, item)] == ["2027-01-15"]
    # A day the quote does not give is dropped, the action kept undated.
    item = db.item(NOTE2)
    db.apply(item, p2(act(BILL, due_on="2027-01-16")), source=NOTE2)
    assert [r["due_on"] for r in actions(db, item)] == [None]
    # A day inside a longer number is not that day.
    text = "Viite 215.1.20270 maksettu."
    item = db.item(text)
    db.apply(item, p2(act("Viite 215.1.20270", due_on="2027-01-15")), source=text)
    assert [r["due_on"] for r in actions(db, item)] == [None]


# --- risk and reflection ---------------------------------------------------------------------


def test_fr_16_8_risk_flagged_item_actions_never_applied(db: Db) -> None:
    item = db.item(NOTE2)
    got, _ = db.apply(item, p2(risk("I felt calm by the lake"), act(BILL)), source=NOTE2)
    assert got == "applied"
    assert actions(db, item) == [] and db.count("proposed_action", item) == 0
    # An item the word list flagged earlier: the same.
    item = db.item(NOTE2)
    with write_tx(db.conn):
        flag_word_list(db.conn, item)
    assert db.apply(item, p2(act(BILL)), source=NOTE2)[0] == "applied"
    assert db.count("proposed_action", item) == 0


def _acting(body: dict[str, Any]) -> httpx.Response:
    """A careful derive/2 model: the known facts, and one action for each promise in them."""
    text = user_text(body)
    found = [k for k in KNOWN if k["quote"] in text]
    ops = [wire_fact(**k) for k in found]
    ops += [
        wire_action(quote=k["quote"], action="phone the plumber")
        for k in found
        if k["type"] == "commitment"
    ]
    return chat_reply(proposal2(*ops))


def test_fr_16_1_reflection_yields_no_action(run: Run) -> None:
    run.fake.on["derive"] = _acting
    reflection = run.add("I sat by the water in Tampere and felt calm; an idea about painting.")
    promise = run.add("I will call the plumber.")
    run.drain()
    assert [f["type"] for f in current_facts(run.holdings, reflection)] == ["place"]
    assert current_action_proposals(run.holdings, reflection) == []
    assert run.count("proposed_action", reflection) == 0
    assert [a["action"] for a in current_action_proposals(run.holdings, promise)] == [
        "phone the plumber"
    ]
    statuses = {r[0] for r in run.holdings.execute("SELECT status FROM proposal")}
    assert statuses == {"applied"}


# --- the reader ------------------------------------------------------------------------------


def test_current_action_proposals_hide_superseded_and_pending(db: Db) -> None:
    item = db.item(NOTE2)
    _, first = db.apply(item, p2(act(BILL, action="first")), source=NOTE2)
    _, second = db.apply(
        item, p2(act(BILL, action="second")), source=NOTE2, supersede_before=True
    )
    assert [a["action"] for a in actions(db, item)] == ["second"]
    assert db.count("proposed_action", item) == 2  # the superseded one kept for a revert
    # A rejected proposal leaves none.
    _, third = db.apply(item, p2(act("zq not there")), source=NOTE2)
    assert db.status(third) == "rejected"
    assert [a["proposal_id"] for a in actions(db, item)] == [second]
    # An item whose import is still running shows none.
    batch = str(uuid.uuid7())
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    db.conn.execute(
        "INSERT INTO import_batch (id, name, layer, status, started_at, beat_at, engine) "
        "VALUES (?, 'made-up', 'own', 'running', ?, ?, 'test')",
        (batch, now, now),
    )
    pending = db.item(NOTE2, import_batch_id=batch)
    db.conn.execute("UPDATE import_batch SET status = 'complete' WHERE id = ?", (batch,))
    db.apply(pending, p2(act(BILL)), source=NOTE2)  # applied while visible ...
    assert len(actions(db, pending)) == 1
    db.conn.execute("UPDATE import_batch SET status = 'reverting' WHERE id = ?", (batch,))
    assert actions(db, pending) == []  # ... and hidden once it is being reverted
    assert first != second


def test_revert_removes_its_proposed_actions(db: Db) -> None:
    item = db.item(NOTE2)
    _, pid = db.apply(item, p2(act(BILL)), source=NOTE2)
    assert revert_proposal(db.conn, db.audit, pid, actor="owner")
    assert db.count("proposed_action", item) == 0
    # A reinterpretation reverted: its actions go, and the ones it superseded come back.
    _, a = db.apply(item, p2(act(BILL, action="old")), source=NOTE2)
    _, b = db.apply(item, p2(act(BILL, action="new")), source=NOTE2, supersede_before=True)
    assert [x["action"] for x in actions(db, item)] == ["new"]
    assert revert_proposal(db.conn, db.audit, b, actor="owner")
    assert [x["action"] for x in actions(db, item)] == ["old"]
    assert db.conn.execute(
        "SELECT count(*) FROM proposed_action WHERE proposal_id = ?", (b,)
    ).fetchone()[0] == 0
    assert a != b


# --- existing items (D1) ---------------------------------------------------------------------


def _derive2_for(marker: str) -> Any:
    """Derive answers derive/2 (with the known facts) for a text holding `marker`, else the
    default derive/1 reply."""

    def derive(body: dict[str, Any]) -> httpx.Response:
        text = user_text(body)
        if marker not in text:
            return chat_reply(
                {
                    "vocabulary": "derive/1",
                    "language": "fi",
                    "operations": [wire_fact(**k) for k in KNOWN if k["quote"] in text],
                }
            )
        return chat_reply(proposal2(*(wire_fact(**k) for k in KNOWN if k["quote"] in text)))

    return derive


def test_queue_for_actions_picks_commitments_and_dates_only(run: Run) -> None:
    run.fake.on["derive"] = _derive2_for("Lauri")
    promise = run.add("I will call the plumber.")
    dated = run.add("Dentist on 3.1.2027.")
    person = run.add("Aino Virtanen visited.")
    risky = run.add("I will call the plumber. Made-up risk note.")
    failed = run.add("I will call the plumber, said the failed one.")
    newer = run.add("Lauri: I will call the plumber.")
    external = run.add("I will call the plumber from the external note.", layer="external")
    locked = run.add("I will call the plumber, locked.", layer="locked")
    run.drain()
    with write_tx(run.holdings):
        flag_word_list(run.holdings, risky)
        run.holdings.execute(
            "UPDATE interpret_state SET status = 'failed' WHERE item_id = ?", (failed,)
        )
    own_only = replace(run.settings(), layers=frozenset({"own"}))
    got = select_for_actions(run.holdings, own_only)
    assert sorted(got) == sorted([promise, dated])
    both = select_for_actions(run.holdings, run.settings())
    assert external in both or "external" not in run.settings().layers
    assert person not in both and newer not in both and locked not in both
    versions = {i: run.state(i)["version"] for i in got}  # type: ignore[index]
    assert queue_for_actions(run.holdings, own_only) == 2
    for i in got:
        row = run.state(i)
        assert row is not None
        assert (row["status"], row["step"], row["attempts"]) == ("waiting", "derive", 0)
        assert row["version"] == versions[i] + 1
    assert select_for_actions(run.holdings, own_only) == ()  # waiting now: not again


def test_queue_for_actions_reuses_readings_and_reads_nothing_again(run: Run) -> None:
    photo = run.image()
    note = run.add("I will call the plumber.")
    run.drain()
    reads = len(run.sent("read"))
    derives = len(run.sent("derive"))
    readings = [r["id"] for r in current_readings(run.holdings, photo)]
    before = sorted(f["value"] for f in current_facts(run.holdings, photo))
    assert readings and "3.1.2027" in before
    assert queue_for_actions(run.holdings, run.settings()) == 2

    def derive(body: dict[str, Any]) -> httpx.Response:
        text = user_text(body)
        ops = [wire_fact(**k) for k in KNOWN if k["quote"] in text]
        if READ_TEXT in text:
            ops.append(wire_action(quote="Kuitti: Tampere 3.1.2027", due_on="2027-01-03"))
        return chat_reply(proposal2(*ops))

    run.fake.on["derive"] = derive
    run.drain()
    assert len(run.sent("read")) == reads  # the photo is not sent again
    assert len(run.sent("derive")) == derives + 2
    assert [r["id"] for r in current_readings(run.holdings, photo)] == readings
    assert sorted(f["value"] for f in current_facts(run.holdings, photo)) == before
    (a,) = current_action_proposals(run.holdings, photo)
    assert (a["due_on"], a["reading_id"]) == ("2027-01-03", readings[0])
    for item in (photo, note):
        statuses = [
            r[0]
            for r in run.holdings.execute(
                "SELECT status FROM proposal WHERE item_id = ? ORDER BY created_at, id", (item,)
            )
        ]
        assert statuses == ["superseded", "applied"], item
        row = run.state(item)
        assert row is not None and row["status"] == "done"
    assert select_for_actions(run.holdings, run.settings()) == ()  # derive/2 applied


def test_estimate_actions_sends_nothing(run: Run) -> None:
    photo = run.image()
    note = run.add("I will call the plumber.")
    run.add("Aino Virtanen visited.")  # no promise, no date: not counted
    run.drain()
    sent = len(run.rec.requests)
    e = est.estimate(run.holdings, run.artifacts, run.ops, actions=True)
    assert (e.items, e.calls, e.images, e.audio_bytes) == (2, 2, 0, 0)
    assert e.by_plan == {"derive_text": 1, "read_image": 1}
    assert e.usd_high > 0 and e.usd_low == pytest.approx(e.usd_high / 3)
    assert len(run.rec.requests) == sent  # nothing was sent
    for i in (photo, note):
        row = run.state(i)
        assert row is not None and row["status"] == "done"  # nothing was written
    for bad in ({"failed": True}, {"held": True}, {"batch_id": "x", "held": True}):
        with pytest.raises(ValueError):
            est.estimate(run.holdings, run.artifacts, run.ops, actions=True, **bad)
