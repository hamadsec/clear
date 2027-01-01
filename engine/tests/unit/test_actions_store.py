"""The action store (Phase 5 Task 3): reads for Today, work-through and the calendar, and the
owner's decisions. No model. Every text here is made up (FR-21.10).
"""

from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from clear.actions import gate, store
from tests.unit.actions_helpers import (
    BILL,
    PASSPORT,
    TODAY,
    G,
    act,
    bill_ops,
    date_fact,
    make_g,
)
from tests.unit.test_interpret_apply import Db
from tests.unit.test_interpret_apply import db as apply_db  # noqa: F401 - the fixture

EARLY_BILL = "Lasku, eräpäivä 1.1.2027, muistutusmaksu 5 €."
WORKS = "Putkiremontti 4.1.2027 - 8.1.2027, vesi poikki."


@pytest.fixture
def g(apply_db: Db, tmp_path: Path) -> Iterator[G]:  # noqa: F811
    got = make_g(apply_db, tmp_path)
    yield got
    got.ops.close()


def early_bill(g: G) -> str:
    """An external bill due 1 January, seen by the gate before that day: it entered on its own,
    and on TODAY it is late (review I3: one first seen late would be a proposal)."""
    item = g.note(
        EARLY_BILL,
        date_fact("1.1.2027", "2027-01-01"),
        act(
            "Lasku, eräpäivä 1.1.2027",
            action="maksa lasku",
            due_on="2027-01-01",
            consequence="muistutusmaksu 5 €",
            set_by_other=True,
            language="fi",
        ),
    )
    g.cycle(now=datetime(2026, 12, 31, 9, 0, tzinfo=UTC))
    return item


def works(g: G) -> str:
    return g.note(
        WORKS,
        date_fact("4.1.2027", "2027-01-04"),
        date_fact("8.1.2027", "2027-01-08"),
        act(
            "Putkiremontti 4.1.2027 - 8.1.2027",
            action=None,
            due_on="2027-01-04",
            ends_on="2027-01-08",
            set_by_other=True,
            language="fi",
        ),
    )


def test_review_focus_4_late_is_computed_in_the_configured_zone(g: G) -> None:
    item = early_bill(g)
    late_evening = datetime(2027, 1, 1, 23, 30, tzinfo=UTC)  # 01:30 on the 2nd in Helsinki
    assert store.local_today(late_evening, "Europe/Helsinki") == date(2027, 1, 2)
    assert store.local_today(late_evening, "UTC") == date(2027, 1, 1)
    assert g.cycle(now=late_evening, tz="UTC").late == 0
    report = gate.recheck_all(g.conn, g.ops, g.db.audit, late_evening, "Europe/Helsinki")
    assert report.late == 1
    a = g.one(item)
    assert a["state"] == "open"
    assert not store.is_late(a, date(2027, 1, 1))
    assert store.is_late(a, date(2027, 1, 2))
    today = store.today_view(g.conn, date(2027, 1, 2), notice_days=3)
    assert [(v.id, v.late) for v in today.actions] == [(a["id"], True)]
    # Deferred past today: not late until that day comes.
    g.decide(a["id"], "defer", today=date(2027, 1, 2), until="2027-01-04")
    a = g.one(item)
    assert not store.is_late(a, date(2027, 1, 3))
    assert store.is_late(a, date(2027, 1, 4))
    assert store.today_view(g.conn, date(2027, 1, 3), notice_days=3).actions == []


def test_review_focus_4_a_deferral_to_today_or_the_past_is_refused(g: G) -> None:
    item = early_bill(g)
    g.cycle()
    a = g.one(item)
    for until in ("2027-01-05", "2027-01-01", "not a day"):
        with pytest.raises(store.BadDecision):
            g.decide(a["id"], "defer", until=until)
    assert g.one(item)["deferred_to"] is None


def test_fr_20_14_a_period_stays_visible_while_under_way(g: G) -> None:
    item = works(g)
    g.cycle()
    a = g.one(item)
    assert (a["kind"], a["state"], a["ends_on"]) == ("just_know", "open", "2027-01-08")
    during = date(2027, 1, 6)
    cal = store.calendar(g.conn, date(2027, 1, 1), date(2027, 1, 31), during)
    assert [d.date for d in cal.days] == [f"2027-01-0{n}" for n in range(4, 9)]
    assert all(not d.late for d in cal.days)
    view = store.get(g.conn, a["id"], during)
    assert view is not None and view.under_way and not view.late
    after = store.get(g.conn, a["id"], date(2027, 1, 9))
    assert after is not None and not after.under_way and not after.late
    # Just know is on the calendar only (plan addition 8).
    assert store.today_view(g.conn, during, notice_days=3).actions == []


def test_today_holds_at_most_four_late_first_and_never_a_count(g: G) -> None:
    early_bill(g)
    for n in range(6):
        g.note(f"{BILL} ({n})", *bill_ops(action=f"maksa sähkölasku {n}"))
    g.cycle()
    today = store.today_view(g.conn, date(2027, 1, 13), notice_days=3)
    assert len(today.actions) == store.TODAY_MAX == 4
    assert today.more is True
    assert today.actions[0].late and today.actions[0].due_on == "2027-01-01"
    assert today.line.startswith("Next: maksa lasku by ")
    assert "Friday 1 January 2027" in today.line
    empty = store.today_view(g.conn, date(2026, 12, 1), notice_days=3)
    assert (empty.actions, empty.more) == ([], False)
    assert empty.line == "Nothing is due in the next three days."


def test_work_through_gives_one_at_a_time_in_order(g: G) -> None:
    bill = early_bill(g)
    passport = g.note(
        PASSPORT,
        act("Renew the passport by 1.3.2027", action="renew it", due_on="2027-03-01",
            consequence="the trip is off"),
    )  # fmt: skip
    g.cycle()
    first = store.next_to_work(g.conn, TODAY, None)
    assert first is not None and first.item_id == bill and first.late
    second = store.next_to_work(g.conn, TODAY, first.id)
    assert second is not None and second.item_id == passport and second.state == "proposed"
    assert store.next_to_work(g.conn, TODAY, second.id) is None


def test_decisions_write_a_change_and_an_audit_line_and_bump_the_version(g: G) -> None:
    item = g.note(
        PASSPORT,
        act("Renew the passport by 1.3.2027", action="renew it", due_on="2027-03-01",
            consequence="the trip is off"),
    )  # fmt: skip
    g.cycle()
    a = g.one(item)
    view = g.decide(a["id"], "accept")
    assert view.state == "open" and view.promoted == "by you"
    row = g.one(item)
    assert (row["promoted_by"], row["version"]) == ("owner", a["version"] + 1)
    with pytest.raises(store.StaleDecision):
        store.decide(
            g.conn, g.db.audit, a["id"], store.Decision(op="done", version=a["version"]),
            store_actor(), TODAY,
        )  # fmt: skip
    with pytest.raises(store.BadDecision):
        g.decide(a["id"], "drop")  # a reason is needed (FR-18.6)
    g.decide(a["id"], "drop", reason="made-up: not going after all")
    row = g.one(item)
    assert (row["state"], row["outcome"], row["reason"]) == (
        "closed",
        "dropped",
        "made-up: not going after all",
    )
    assert row["closed_at"] is not None
    assert g.changes(item) == ["action.propose", "action.accept", "action.drop"]
    ops = [r["op"] for r in g.db.audit_conn.execute("SELECT op FROM audit ORDER BY seq")]
    assert "action.accept" in ops and "action.drop" in ops
    with pytest.raises(store.ActionNotFound):
        store.decide(
            g.conn, g.db.audit, "no-such-id", store.Decision(op="done", version=0),
            store_actor(), TODAY,
        )  # fmt: skip


def test_reject_is_never_proposed_again_from_the_same_key(g: G) -> None:
    item = g.note(
        PASSPORT,
        act("Renew the passport by 1.3.2027", action="renew it", due_on="2027-03-01"),
    )
    g.cycle()
    a = g.one(item)
    g.decide(a["id"], "reject", reason="made-up: already done")
    g.derive(
        item,
        PASSPORT,
        act("Renew the passport by 1.3.2027", action="renew", due_on="2027-03-01"),
        again=True,
    )
    g.cycle()
    row = g.one(item)
    assert (row["state"], row["outcome"]) == ("closed", "rejected")


def test_start_now_makes_a_gated_action_a_proposal_and_kind_overrides(g: G) -> None:
    item = g.note(
        "Kun remontti on valmis, soita siivoojalle.",
        act("Kun remontti on valmis, soita siivoojalle", action="soita siivoojalle"),
    )
    g.cycle()
    a = g.one(item)
    assert (a["state"], a["kind"]) == ("waiting_gate", "errand")
    view = g.decide(a["id"], "start_now")
    assert view.state == "proposed"
    view = g.decide(a["id"], "kind", kind="must_do")
    assert view.kind == "must_do" and view.kind_words == "Must do"
    with pytest.raises(store.BadDecision):
        g.decide(a["id"], "kind", kind="urgent")
    g.cycle()
    g.cycle()
    assert g.one(item)["state"] == "proposed"  # the owner's start stays


def test_by_kind_lists_one_kind_newest_first(g: G) -> None:
    early_bill(g)
    g.note("Anna will send the contract.", act(
        "Anna will send the contract", action=None, owed_by="other", other_party="Anna"
    ))  # fmt: skip
    g.cycle()
    waiting = store.by_kind(g.conn, "waiting_on", TODAY, before=None, limit=20)
    assert [v.other_party for v in waiting] == ["Anna"]
    assert store.by_kind(g.conn, "decide", TODAY, before=None, limit=20) == []


def store_actor() -> store.Actor:
    return store.Actor("owner", "owner")


def test_waiting_on_since_is_the_local_day_of_the_capture(g: G) -> None:
    """Task 4: the store has the zone, so "since" is a local day (FR-20.16)."""
    item = g.note(
        "Anna will send the contract.",
        act("Anna will send the contract", action=None, owed_by="other", other_party="Anna"),
        captured_at="2026-12-01T23:30:00Z",
    )
    g.cycle()
    a = g.one(item)["id"]
    utc = store.get(g.conn, a, TODAY)
    helsinki = store.get(g.conn, a, TODAY, tz="Europe/Helsinki")
    assert utc is not None and helsinki is not None
    assert (utc.since, helsinki.since) == ("2026-12-01", "2026-12-02")


# --- phase review fix wave: M1, M5 ------------------------------------------------------------


def test_review_m1_today_with_only_proposals_does_not_say_nothing_is_due(g: G) -> None:
    g.note(
        PASSPORT,
        act("Renew the passport by 1.3.2027", action="renew it", due_on="2027-03-01",
            consequence="the trip is off"),
    )  # fmt: skip
    g.cycle()
    today = store.today_view(g.conn, TODAY, notice_days=3)
    assert [v.state for v in today.actions] == ["proposed"]
    assert today.line == "Clear has something for you to look at."


def test_review_m5_a_passed_deferral_puts_the_action_back_on_its_due_day(g: G) -> None:
    item = g.note(
        PASSPORT,
        act("Renew the passport by 1.3.2027", action="renew it", due_on="2027-03-01",
            consequence="the trip is off"),
    )  # fmt: skip
    g.cycle()
    g.decide(g.one(item)["id"], "defer", until="2027-01-10")
    while_deferred = store.calendar(g.conn, date(2027, 1, 1), date(2027, 3, 31), TODAY)
    assert [d.date for d in while_deferred.days] == ["2027-01-10"]
    later = store.calendar(g.conn, date(2027, 1, 1), date(2027, 3, 31), date(2027, 1, 12))
    assert [d.date for d in later.days] == ["2027-03-01"]
