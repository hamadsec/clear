"""`interpret queue --failed` and `estimate --failed` (0.3.5): read again the items whose latest
pass left them with no interpretation. Every text here is made up (FR-21.10)."""

import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from clear.interpret import estimate as est
from clear.interpret.points import TOO_LONG
from clear.interpret.queue import Retryable, queue_failed, select_failed, stamp
from clear.interpret.settings import InterpretSettings
from tests.unit.interpret_helpers import chat_reply, proposal, wire_fact
from tests.unit.test_interpret_loop import Run
from tests.unit.test_interpret_loop import run as loop_run  # noqa: F401 - the fixture


@pytest.fixture
def run(loop_run: Run) -> Iterator[Run]:  # noqa: F811
    """The made-up install of the worker tests, with its fixture under another name."""
    yield loop_run


def _state(run: Run, item: str, status: str, reason: str | None = None) -> None:
    run.holdings.execute(
        "INSERT OR REPLACE INTO interpret_state (item_id, status, reason, updated_at) "
        "VALUES (?, ?, ?, ?)",
        (item, status, reason, stamp(datetime.now(UTC))),
    )


def _proposal(
    run: Run,
    item: str,
    status: str,
    created_at: str,
    *,
    chunk: int = 0,
    reading: str | None = None,
) -> None:
    run.holdings.execute(
        "INSERT INTO proposal (id, item_id, vocabulary, model, created_at, status, body, chunk, "
        "reading_id) VALUES (?, ?, 'derive/1', 'made-up', ?, ?, '{}', ?, ?)",
        (str(uuid.uuid7()), item, created_at, status, chunk, reading),
    )


def _reading(run: Run, item: str, created_at: str, kind: str = "scan-text") -> str:
    rid = str(uuid.uuid7())
    run.holdings.execute(
        "INSERT INTO reading (id, item_id, kind, mechanism, text, created_at) "
        "VALUES (?, ?, ?, 'code', 'made-up words', ?)",
        (rid, item, kind, created_at),
    )
    return rid


def _layers(run: Run, *layers: str) -> InterpretSettings:
    return replace(run.settings(), layers=frozenset(layers))  # type: ignore[arg-type]


def test_failed_and_rejected_items_are_selected(run: Run) -> None:
    failed, rejected, applied = run.add(), run.add(), run.add()
    _state(run, failed, "failed", "the provider would not take this request (HTTP 400)")
    _state(run, rejected, "done", "one interpretation was rejected")
    _proposal(run, rejected, "rejected", "2026-03-01T00:00:00.000000Z")
    _state(run, applied, "done")
    _proposal(run, applied, "applied", "2026-03-01T00:00:00.000000Z")
    got = select_failed(run.holdings, run.settings())
    assert sorted(got.item_ids) == sorted([failed, rejected])
    assert got.skipped_at_largest_budget == ()


def test_rejected_then_applied_later_is_not_selected(run: Run) -> None:
    item = run.add()
    _state(run, item, "done")
    _proposal(run, item, "rejected", "2026-03-01T00:00:00.000000Z")
    _proposal(run, item, "applied", "2026-03-02T00:00:00.000000Z")
    assert select_failed(run.holdings, run.settings()) == Retryable((), ())
    # A later pass rejected while the older one still stands: no interpretation from that pass.
    other = run.add()
    _state(run, other, "done")
    _proposal(run, other, "applied", "2026-03-01T00:00:00.000000Z")
    _proposal(run, other, "rejected", "2026-03-02T00:00:00.000000Z")
    assert select_failed(run.holdings, run.settings()).item_ids == (other,)


def _at(day: int, second: int = 0) -> str:
    return f"2026-03-{day:02d}T00:00:{second:02d}.000000Z"


def test_latest_pass_judged_as_a_whole_over_original_text(run: Run) -> None:
    """Phase 4 review I1: one pass over a long note proposes per chunk. Any applied chunk of
    the latest pass is an interpretation, whatever the chunk order."""
    all_rejected, first_applied, last_applied, older_applied = (run.add() for _ in range(4))
    for item in (all_rejected, first_applied, last_applied, older_applied):
        _state(run, item, "done", "one interpretation was rejected")
    _proposal(run, all_rejected, "rejected", _at(1, 0), chunk=0)
    _proposal(run, all_rejected, "rejected", _at(1, 1), chunk=1)
    _proposal(run, first_applied, "applied", _at(1, 0), chunk=0)
    _proposal(run, first_applied, "rejected", _at(1, 1), chunk=1)
    _proposal(run, last_applied, "rejected", _at(1, 0), chunk=0)
    _proposal(run, last_applied, "applied", _at(1, 1), chunk=1)
    # An older pass applied; the newer pass rejected every chunk: selected, as before.
    _proposal(run, older_applied, "applied", _at(1, 0), chunk=0)
    _proposal(run, older_applied, "applied", _at(1, 1), chunk=1)
    _proposal(run, older_applied, "rejected", _at(2, 0), chunk=0)
    _proposal(run, older_applied, "rejected", _at(2, 1), chunk=1)
    got = select_failed(run.holdings, run.settings()).item_ids
    assert sorted(got) == sorted([all_rejected, older_applied])


def test_latest_pass_judged_as_a_whole_over_readings(run: Run) -> None:
    """A mixed PDF: one pass records the scan and the text, then proposes per chunk of each."""
    mixed, rejected, reread = run.add(), run.add(), run.add()
    for item in (mixed, rejected, reread):
        _state(run, item, "done", "one interpretation was rejected")
    scan, text = _reading(run, mixed, _at(1, 0)), _reading(run, mixed, _at(1, 1), "pdf-text")
    _proposal(run, mixed, "applied", _at(1, 2), reading=scan)
    _proposal(run, mixed, "rejected", _at(1, 3), reading=text)
    scan, text = _reading(run, rejected, _at(1, 0)), _reading(run, rejected, _at(1, 1), "pdf-text")
    _proposal(run, rejected, "rejected", _at(1, 2), reading=scan)
    _proposal(run, rejected, "rejected", _at(1, 3), reading=text, chunk=1)
    # Read again later: the new readings' proposals are all rejected, the old pass applied.
    old = _reading(run, reread, _at(1, 0))
    _proposal(run, reread, "applied", _at(1, 1), reading=old)
    new_scan, new_text = _reading(run, reread, _at(2, 0)), _reading(run, reread, _at(2, 1))
    _proposal(run, reread, "rejected", _at(2, 2), reading=new_scan)
    _proposal(run, reread, "rejected", _at(2, 3), reading=new_text)
    got = select_failed(run.holdings, run.settings()).item_ids
    assert sorted(got) == sorted([rejected, reread])


def test_only_the_exact_too_long_failure_is_left_out(run: Run) -> None:
    """Phase 4 review I2: a done mixed PDF carries the SCAN_SKIPPED note, which holds the
    TOO_LONG words; its text part was rejected, so it is read again, not left out."""
    from clear.interpret.loop import SCAN_SKIPPED

    mixed, long_scan = run.add(), run.add()
    _state(run, mixed, "done", f"{SCAN_SKIPPED}; one interpretation was rejected: made up")
    _proposal(run, mixed, "rejected", _at(1))
    _state(run, long_scan, "failed", TOO_LONG)
    got = select_failed(run.holdings, run.settings())
    assert got.item_ids == (mixed,) and got.skipped_at_largest_budget == (long_scan,)


def test_estimate_failed_counts_the_items_left_out(run: Run) -> None:
    long_scan, plain = run.add(), run.add()
    _state(run, long_scan, "failed", TOO_LONG)
    _state(run, plain, "failed", "tried and could not be read")
    e = est.estimate(run.holdings, run.artifacts, run.ops, failed=True)
    assert (e.items, e.left_out_too_long) == (1, 1)


def test_locked_and_unpermitted_layers_never_selected(run: Run) -> None:
    own, external, locked = run.add(), run.add(layer="external"), run.add(layer="locked")
    for item in (own, external, locked):  # a 'locked' row planted in holdings
        _state(run, item, "failed", "tried and could not be read")
    got = select_failed(run.holdings, _layers(run, "own"))
    assert got.item_ids == (own,)
    both = select_failed(run.holdings, _layers(run, "own", "external", "locked"))
    assert locked not in both.item_ids and set(both.item_ids) == {own, external}


def test_pending_import_items_never_selected(run: Run) -> None:
    batch = str(uuid.uuid7())
    now = stamp(datetime.now(UTC))
    run.holdings.execute(
        "INSERT INTO import_batch (id, name, layer, status, started_at, beat_at, engine) "
        "VALUES (?, 'made-up', 'own', 'running', ?, ?, 'test')",
        (batch, now, now),
    )
    item = run.add(batch=batch)
    _state(run, item, "failed", "tried and could not be read")
    assert select_failed(run.holdings, run.settings()).item_ids == ()
    assert queue_failed(run.holdings, run.settings()) == 0
    run.holdings.execute("UPDATE import_batch SET status = 'complete' WHERE id = ?", (batch,))
    assert select_failed(run.holdings, run.settings()).item_ids == (item,)


def test_scan_cut_short_at_largest_budget_is_listed_not_queued(run: Run) -> None:
    long_scan, plain = run.add(), run.add()
    _state(run, long_scan, "failed", TOO_LONG)
    _state(run, plain, "failed", "tried and could not be read")
    got = select_failed(run.holdings, run.settings())
    assert got.item_ids == (plain,) and got.skipped_at_largest_budget == (long_scan,)
    assert queue_failed(run.holdings, run.settings()) == 1
    row = run.state(long_scan)
    assert row is not None and row["status"] == "failed" and row["reason"] == TOO_LONG


def test_queue_failed_sets_waiting_and_bumps_version(run: Run) -> None:
    item = run.add()
    _state(run, item, "failed", "tried and could not be read")
    run.holdings.execute(
        "UPDATE interpret_state SET attempts = 3, step = NULL, version = 4 WHERE item_id = ?",
        (item,),
    )
    assert queue_failed(run.holdings, run.settings()) == 1
    row = run.state(item)
    assert row is not None
    got = (row["status"], row["step"], row["attempts"], row["version"])
    assert got == ("waiting", "read", 0, 5)
    assert row["next_try_at"] is None and row["reason"] is None
    assert queue_failed(run.holdings, run.settings()) == 0  # now waiting: not again


def test_estimate_failed_counts_and_sends_nothing(run: Run) -> None:
    a, b, _fine = run.add(), run.add(), run.add()
    _state(run, a, "failed", "tried and could not be read")
    _state(run, b, "done")
    _proposal(run, b, "rejected", "2026-03-01T00:00:00.000000Z")
    e = est.estimate(run.holdings, run.artifacts, run.ops, failed=True)
    assert (e.items, e.by_plan, e.calls) == (2, {"derive_text": 2}, 2)
    assert e.usd_high > 0 and run.rec.requests == []
    row = run.state(a)
    assert row is not None and row["status"] == "failed"  # nothing was written
    for bad in ({"held": True}, {"batch_id": "x"}):
        try:
            est.estimate(run.holdings, run.artifacts, run.ops, failed=True, **bad)
        except ValueError:
            continue
        raise AssertionError("failed together with held or a batch must be refused")


def test_requeued_item_is_read_and_supersedes_only_on_success(run: Run) -> None:
    item = run.add()
    run.drain()
    first = run.quotes(item)
    assert first
    # The next pass is rejected: the item has no interpretation from its latest pass.
    run.holdings.execute(
        "UPDATE interpret_state SET status = 'waiting', step = 'read' WHERE item_id = ?", (item,)
    )
    run.fake.on["derive"] = lambda b: chat_reply(proposal(wire_fact(quote="not in the text")))
    run.drain()
    assert run.quotes(item) == first
    assert select_failed(run.holdings, run.settings()).item_ids == (item,)
    assert queue_failed(run.holdings, run.settings()) == 1
    run.fake.on["derive"] = lambda b: chat_reply(proposal(wire_fact(type="place", quote="Tampere")))
    run.drain()
    assert run.quotes(item) == ["Tampere"]
    statuses = [
        r[0]
        for r in run.holdings.execute(
            "SELECT status FROM proposal WHERE item_id = ? ORDER BY created_at", (item,)
        )
    ]
    assert statuses == ["superseded", "rejected", "applied"]
    assert select_failed(run.holdings, run.settings()).item_ids == ()
