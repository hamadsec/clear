"""The daily reminder (Phase 5 Task 5): when it is due, what it names, what it says, and what a
push service's answers do. Actions are written as the worker writes them (derive/2, then the
gate). The push hosts are a MockTransport. Every text here is made up (FR-21.10).
"""

import json
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from clear.config import Config
from clear.db import open_db, write_tx
from clear.remind import daily, push
from clear.remind import settings as reminder
from tests.unit.actions_helpers import TODAY, G, act, date_fact, make_g
from tests.unit.remind_helpers import Device, PushStub, add_device
from tests.unit.test_interpret_apply import Db
from tests.unit.test_interpret_apply import db as apply_db  # noqa: F401 - the fixture

CFG = replace(Config(), timezone="UTC")
AT_EIGHT = datetime(2027, 1, 5, 8, 0, 30, tzinfo=UTC)  # TODAY, just after the reminder time
MARKER = "zqvx-remind-marker"


@pytest.fixture
def g(apply_db: Db, tmp_path: Path) -> Iterator[G]:  # noqa: F811
    got = make_g(apply_db, tmp_path)
    yield got
    got.ops.close()


@pytest.fixture
def key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


@pytest.fixture
def stub(g: G) -> PushStub:
    s = PushStub()
    add_device(g.ops, s.add(Device()))
    return s


def on(ops: sqlite3.Connection, time: str = "08:00") -> None:
    reminder.save(ops, reminder.Reminder(on=True, time=time))


def dated(g: G, day: date, words: str = "made-up invoice", **kw: object) -> str:
    """An open action (a date someone else set, backed by a date fact) due on `day`."""
    when = f"{day.day}.{day.month}.{day.year}"
    quote = f"{words} due {when}"
    item = g.note(
        f"{quote}, late fee 5 €.",
        date_fact(when, day.isoformat()),
        act(quote, action=f"pay the {words}", due_on=day.isoformat(), set_by_other=True) | kw,
    )
    return item


def run(
    g: G,
    key: ec.EllipticCurvePrivateKey | None,
    stub: PushStub,
    now: datetime = AT_EIGHT,
    cfg: Config = CFG,
    waits: list[float] | None = None,
    ops: sqlite3.Connection | None = None,
) -> str | None:
    def wait(seconds: float) -> bool:
        (waits if waits is not None else []).append(seconds)
        return False

    stub.now = now
    with stub.client() as client:
        return daily.run_daily(g.conn, ops or g.ops, g.db.audit, key, client, cfg, now, wait=wait)


def notices(ops: sqlite3.Connection) -> list[sqlite3.Row]:
    return ops.execute("SELECT * FROM notice ORDER BY at").fetchall()


# --- at most one a day -----------------------------------------------------------------------


def test_fr_7_3_nfr_8_1_at_most_one_daily_message(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub, tmp_path: Path
) -> None:
    on(g.ops)
    dated(g, TODAY + timedelta(days=2))
    g.cycle()
    second = open_db(tmp_path / "ops.db")  # a second worker, its own connection
    try:
        assert run(g, key, stub) == "sent"
        assert run(g, key, stub, ops=second) is None  # two workers
        assert run(g, key, stub, now=AT_EIGHT + timedelta(minutes=1)) is None  # two cycles
        assert run(g, key, stub, now=AT_EIGHT - timedelta(minutes=0, seconds=20)) is None
    finally:
        second.close()
    restarted = open_db(tmp_path / "ops.db")  # a restart: new connections
    try:
        assert run(g, key, stub, now=AT_EIGHT + timedelta(hours=1), ops=restarted) is None
    finally:
        restarted.close()
    assert len(stub.received) == 1
    assert [n["kind"] for n in notices(g.ops)] == ["daily"]
    with pytest.raises(sqlite3.IntegrityError):  # the index makes a second one impossible
        with write_tx(g.ops):
            g.ops.execute(
                "INSERT INTO notice (id, at, local_day, kind, outcome) "
                "VALUES ('x', '2027-01-05T09:00:00Z', '2027-01-05', 'daily', 'wanted')"
            )


def test_due_only_after_the_time_within_the_window_and_once(g: G) -> None:
    assert not daily.due(g.ops, AT_EIGHT, "UTC")  # off
    on(g.ops)
    assert not daily.due(g.ops, AT_EIGHT - timedelta(minutes=1), "UTC")
    assert daily.due(g.ops, AT_EIGHT, "UTC")
    assert daily.due(g.ops, AT_EIGHT + timedelta(hours=3, minutes=59), "UTC")
    assert not daily.due(g.ops, AT_EIGHT + timedelta(hours=daily.CATCH_UP_HOURS), "UTC")


def test_nfr_8_5_nothing_dated_means_no_message(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops)
    dated(g, TODAY + timedelta(days=9))  # outside the notice days
    g.cycle()
    assert run(g, key, stub) == "nothing"
    assert stub.calls == 0
    (n,) = notices(g.ops)
    assert (n["outcome"], n["sent"], n["action_ids"]) == ("nothing", 0, "[]")


def test_fr_7_1_obligation_raised_before_it_is_due(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops)
    soon = dated(g, TODAY + timedelta(days=3), "made-up water bill")  # D2 (a): three days
    later = dated(g, TODAY + timedelta(days=4), "made-up phone bill")
    g.cycle()
    assert run(g, key, stub) == "sent"
    (n,) = notices(g.ops)
    assert json.loads(n["action_ids"]) == [g.one(soon)["id"]]
    assert g.one(soon)["notified_on"] == TODAY.isoformat()
    assert g.one(later)["notified_on"] is None
    (payload,) = stub.payloads()
    assert payload["body"] == "Something in Clear is dated for Friday 8 January 2027."


def at(day: date) -> datetime:
    return datetime.combine(day, AT_EIGHT.timetz())


def test_nfr_8_4_never_named_again_within_14_days(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops)
    soon = dated(g, TODAY + timedelta(days=3), "made-up water bill")
    far = dated(g, TODAY + timedelta(days=40), "made-up tax return")
    g.cycle()
    g.decide(g.one(far)["id"], "replace", next_action="made-up step", trigger_on=TODAY.isoformat())
    assert run(g, key, stub) == "sent"
    assert json.loads(notices(g.ops)[0]["action_ids"]) == sorted(
        [g.one(soon)["id"], g.one(far)["id"]]
    )
    for n in (1, 2, 3):  # still within the notice days, and not late: not named again
        day = TODAY + timedelta(days=n)
        g.cycle(now=at(day))
        assert run(g, key, stub, now=at(day)) == "nothing"
    # Re-dated by the owner, but within 14 days of being named: not named again.
    ten = TODAY + timedelta(days=10)
    g.decide(g.one(far)["id"], "defer", today=ten - timedelta(days=1), until=ten.isoformat())
    assert run(g, key, stub, now=at(ten)) == "nothing"
    # Re-dated by the owner and named 14 or more days ago: that day it may be named once more.
    twenty = TODAY + timedelta(days=20)
    g.decide(g.one(far)["id"], "defer", today=twenty - timedelta(days=1), until=twenty.isoformat())
    assert run(g, key, stub, now=at(twenty)) == "sent"
    assert json.loads(notices(g.ops)[-1]["action_ids"]) == [g.one(far)["id"]]
    assert len(stub.received) == 2


def test_review_focus_1_late_deferred_proposed_just_know_never_pushed(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops)
    late = dated(g, TODAY - timedelta(days=1), "made-up late bill")
    g.cycle(now=AT_EIGHT - timedelta(days=2))  # seen before its day: it entered on its own
    deferred = dated(g, TODAY + timedelta(days=1), "made-up deferred bill")
    proposed = dated(g, TODAY + timedelta(days=1), "made-up proposed bill", set_by_other=False)
    know = dated(g, TODAY + timedelta(days=1), "made-up concert", action=None)
    dropped = dated(g, TODAY + timedelta(days=2), "made-up dropped bill")
    g.cycle()
    assert g.one(late)["state"] == "open"
    assert g.one(proposed)["state"] == "proposed"
    assert g.one(know)["kind"] == "just_know" and g.one(know)["state"] == "open"
    day_before = TODAY - timedelta(days=1)
    g.decide(g.one(deferred)["id"], "defer", today=day_before, until="2027-01-20")
    g.decide(g.one(dropped)["id"], "drop", reason="made-up reason")
    assert run(g, key, stub) == "nothing"
    assert stub.calls == 0


def test_fr_18_14_just_know_never_interrupts(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops)
    item = dated(g, TODAY + timedelta(days=1))
    g.cycle()
    g.decide(g.one(item)["id"], "kind", kind="just_know")  # the owner's kind counts
    assert run(g, key, stub) == "nothing"
    assert stub.calls == 0


def test_fr_16_8_risk_flagged_actions_never_in_a_message(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops)
    item = dated(g, TODAY + timedelta(days=1))
    g.cycle()
    with write_tx(g.conn):
        g.conn.execute(
            "INSERT INTO item_flag (item_id, kind, source, at) "
            "VALUES (?, 'risk', 'derive', '2027-01-05T07:00:00Z')",
            (item,),
        )
    assert run(g, key, stub) == "nothing"  # even before the gate withholds it
    assert stub.calls == 0


def test_nfr_8_3_no_message_names_more_than_four(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops)
    items = [dated(g, TODAY + timedelta(days=n % 3), f"made-up bill {n}") for n in range(6)]
    g.cycle()
    assert run(g, key, stub) == "sent"
    (n,) = notices(g.ops)
    named = json.loads(n["action_ids"])
    assert len(named) == 4
    marked = [i for i in items if g.one(i)["notified_on"] == TODAY.isoformat()]
    assert sorted(g.one(i)["id"] for i in marked) == sorted(named)
    (payload,) = stub.payloads()
    assert payload["body"] == (
        "Some things in Clear are dated between Tuesday 5 January 2027 and "
        "Wednesday 6 January 2027."
    )


def test_review_focus_1_missed_time_is_skipped_not_sent_late(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops)
    dated(g, TODAY + timedelta(days=1))
    g.cycle()
    five_hours_late = AT_EIGHT + timedelta(hours=5)  # the worker starts 5 h after the time
    assert run(g, key, stub, now=five_hours_late) == "skipped"
    assert run(g, key, stub, now=five_hours_late + timedelta(hours=1)) is None
    assert stub.calls == 0
    (n,) = notices(g.ops)
    assert n["reason"] == "the reminder time had passed"
    # Within the catch-up window it is still sent, the next day.
    tomorrow = AT_EIGHT + timedelta(days=1, hours=3)
    assert run(g, key, stub, now=tomorrow) == "sent"


def test_review_focus_4_today_is_the_local_day(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    helsinki = replace(CFG, timezone="Europe/Helsinki")
    on(g.ops, "00:15")
    dated(g, TODAY)  # due 5 January
    dated(g, TODAY - timedelta(days=1), "made-up late bill")  # 4 January: late there, already
    now = datetime(2027, 1, 4, 22, 30, tzinfo=UTC)  # 00:30 on 5 January in Helsinki
    g.cycle(now=now, tz="Europe/Helsinki")
    assert run(g, key, stub, now=now, cfg=helsinki) == "sent"
    (n,) = notices(g.ops)
    assert n["local_day"] == "2027-01-05"
    (payload,) = stub.payloads()
    assert payload["body"] == "Something in Clear is dated for Tuesday 5 January 2027."


def test_reminders_off_or_no_key_send_nothing(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    dated(g, TODAY + timedelta(days=1))
    g.cycle()
    assert run(g, key, stub) == "off"  # off by default
    on(g.ops)
    tomorrow = AT_EIGHT + timedelta(days=1)
    assert run(g, None, stub, now=tomorrow) == "off"  # no push key
    assert stub.calls == 0
    assert notices(g.ops) == []  # nothing recorded: turning it on later today still works
    later_today = tomorrow + timedelta(hours=1)
    assert run(g, key, stub, now=later_today) == "sent"


def test_turned_on_after_its_time_passed_off_is_sent_within_the_window(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    """Off at 08:00; at 09:00 the owner turns it on for 10:00: that day's message comes."""
    dated(g, TODAY + timedelta(days=1))
    g.cycle()
    assert run(g, key, stub) == "off"
    on(g.ops, "10:00")
    assert run(g, key, stub, now=AT_EIGHT + timedelta(hours=1)) is None  # before its time
    assert run(g, key, stub, now=AT_EIGHT + timedelta(hours=2)) == "sent"


# --- what it says ------------------------------------------------------------------------------


def _named(*days: str) -> list[daily.Named]:
    return [daily.Named(day=d, title=f"{MARKER} {n}", titled=True) for n, d in enumerate(days)]


def test_fr_20_16_notification_dates_are_absolute_and_have_no_count() -> None:
    for named in (_named("2027-01-05"), _named("2027-01-05", "2027-01-05", "2027-01-07")):
        w = daily.wording(named, TODAY, "UTC", titles=False)
        assert set(w) == {"title", "body", "url"}
        assert (w["title"], w["url"]) == ("Clear", "/#/today")
        left = w["body"]
        for d in {n.day for n in named}:
            left = left.replace(daily.day_words(d), "")
        assert not re.search(r"\d", left)  # no number of things, only absolute dates
        for word in ("one", "two", "three", "four", "today", "tomorrow", "soon", "missed"):
            assert word not in left.lower().split()
        for phrase in ("streak", "overdue", "don't forget", "missed"):
            assert phrase not in w["body"].lower()
    two_days = daily.wording(_named("2027-01-07", "2027-01-05"), TODAY, "UTC", titles=False)
    assert two_days["body"] == (
        "Some things in Clear are dated between Tuesday 5 January 2027 and Thursday 7 January 2027."
    )


def test_d3_b_notification_holds_no_words_from_items(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops)
    item = dated(g, TODAY + timedelta(days=1), f"{MARKER} invoice")
    g.cycle()
    g.decide(g.one(item)["id"], "replace", next_action=f"{MARKER} own next step")
    assert run(g, key, stub) == "sent"
    (got,) = stub.received
    raw = json.dumps(got.payload) + json.dumps(got.headers)
    assert MARKER not in raw and "invoice" not in raw
    assert got.payload == {
        "title": "Clear",
        "body": "Something in Clear is dated for Wednesday 6 January 2027.",
        "url": "/#/today",
    }
    assert len(json.dumps(got.payload).encode()) <= push.PAYLOAD_MAX


def test_d3_a_titles_name_only_the_owners_own_words() -> None:
    named = [
        daily.Named(day="2027-01-06", title="made-up own step", titled=True),
        daily.Named(day="2027-01-07", title="made-up proposed step", titled=False),
    ]
    w = daily.wording(named, TODAY, "UTC", titles=True)
    assert "made-up own step" in w["body"] and "Wednesday 6 January 2027" in w["body"]
    assert "made-up proposed step" not in w["body"]


# --- what the push service answers -------------------------------------------------------------


def test_review_focus_5_gone_subscription_is_dropped(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops)
    item = dated(g, TODAY + timedelta(days=1))
    g.cycle()
    stub.answers = [(410, {})]
    assert run(g, key, stub) == "failed"
    assert stub.calls == 1  # not retried
    assert g.ops.execute("SELECT count(*) FROM push_subscription").fetchone()[0] == 0
    assert g.one(item)["notified_on"] is None  # no device took it
    tomorrow = AT_EIGHT + timedelta(days=1)
    run(g, key, stub, now=tomorrow)
    assert stub.calls == 1  # not tried tomorrow either


def test_review_focus_5_rate_limited_is_retried_twice_at_most(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops)
    dated(g, TODAY + timedelta(days=1))
    g.cycle()
    stub.answers = [(429, {"Retry-After": "3600"})] * 5
    waits: list[float] = []
    assert run(g, key, stub, waits=waits) == "failed"
    assert stub.calls == 3  # the first try and two retries
    assert waits == [600, 600]  # Retry-After honoured up to ten minutes
    (sub,) = g.ops.execute("SELECT * FROM push_subscription").fetchall()
    assert (sub["last_status"], sub["failures"]) == (429, 1)
    (n,) = notices(g.ops)
    assert (n["outcome"], n["sent"], n["failed"]) == ("failed", 0, 1)


def test_a_5xx_then_success_is_sent(g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub) -> None:
    on(g.ops)
    item = dated(g, TODAY + timedelta(days=1))
    g.cycle()
    stub.answers = [(503, {})]
    waits: list[float] = []
    assert run(g, key, stub, waits=waits) == "sent"
    assert stub.calls == 2 and len(waits) == 1
    assert g.one(item)["notified_on"] == TODAY.isoformat()
    (sub,) = g.ops.execute("SELECT * FROM push_subscription").fetchall()
    assert (sub["last_status"], sub["failures"]) == (201, 0) and sub["last_ok_at"]


def test_no_retry_past_the_window(g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub) -> None:
    on(g.ops)
    dated(g, TODAY + timedelta(days=1))
    g.cycle()
    stub.answers = [(429, {"Retry-After": "600"})] * 3
    near_end = AT_EIGHT + timedelta(hours=daily.CATCH_UP_HOURS) - timedelta(minutes=5)
    assert run(g, key, stub, now=near_end) == "failed"
    assert stub.calls == 1


def test_another_refusal_keeps_the_subscription_and_status_says_so(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops)
    dated(g, TODAY + timedelta(days=1))
    g.cycle()
    g.ops.execute("INSERT INTO setting (key, value) VALUES ('push.public_key', '\"made-up\"')")
    stub.answers = [(403, {})]
    assert run(g, key, stub) == "failed"
    assert stub.calls == 1
    (sub,) = g.ops.execute("SELECT * FROM push_subscription").fetchall()
    assert sub["last_status"] == 403
    assert reminder.status_line(g.ops) == "the phone refused the last reminder"


def test_one_device_taking_it_is_enough(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops)
    item = dated(g, TODAY + timedelta(days=1))
    g.cycle()
    add_device(g.ops, stub.add(Device(endpoint="https://fcm.googleapis.com/fcm/send/made-up")))
    stub.answers = [(201, {}), (400, {})]
    assert run(g, key, stub) == "sent"
    (n,) = notices(g.ops)
    assert (n["sent"], n["failed"]) == (1, 1)
    assert g.one(item)["notified_on"] == TODAY.isoformat()


def test_a_run_row_holds_counts_only(g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub) -> None:
    on(g.ops)
    dated(g, TODAY + timedelta(days=1), f"{MARKER} bill")
    g.cycle()
    run(g, key, stub)
    (row,) = g.ops.execute(
        "SELECT * FROM run WHERE service = 'worker' AND kind = 'remind'"
    ).fetchall()
    assert row["result"] == "ok"
    assert json.loads(row["detail"]) == {"failed": 0, "sent": 1}
    assert MARKER not in (row["detail"] or "")
    assert "apple" not in (row["detail"] or "")


# --- test messages -----------------------------------------------------------------------------


def test_test_message_is_sent_on_request_only(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    stub.now = AT_EIGHT
    with stub.client() as client:
        assert daily.run_tests(g.ops, key, client, CFG, AT_EIGHT) == 0
        assert stub.calls == 0
        daily.want_test(g.ops, AT_EIGHT, "UTC")
        daily.want_test(g.ops, AT_EIGHT, "UTC")  # a second tap while one waits: still one
        assert daily.run_tests(g.ops, key, client, CFG, AT_EIGHT) == 1
        assert daily.run_tests(g.ops, key, client, CFG, AT_EIGHT) == 0
    (got,) = stub.received
    assert got.payload["title"] == "Clear" and got.payload["url"] == "/#/today"
    assert "topic" not in got.headers
    assert [(n["kind"], n["outcome"]) for n in notices(g.ops)] == [("test", "sent")]


# --- phase review fix wave: M10, M15 ----------------------------------------------------------


def test_review_m10_a_passed_time_is_skipped_with_a_true_reason(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    on(g.ops, "01:00")  # turned on, while running, for a time more than 4 h ago
    dated(g, TODAY + timedelta(days=1))
    g.cycle()
    assert run(g, key, stub, now=AT_EIGHT) == "skipped"
    (n,) = notices(g.ops)
    assert n["reason"] == "the reminder time had passed"


HELSINKI = replace(CFG, timezone="Europe/Helsinki")


def test_review_m15_spring_forward_gap_sends_once_after_the_jump(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    """2027-03-28 in Helsinki: 03:00 EET jumps to 04:00 EEST, so 03:30 never happens."""
    on(g.ops, "03:30")
    day = date(2027, 3, 28)
    before = datetime(2027, 3, 28, 0, 59, tzinfo=UTC)  # 02:59 EET
    after = datetime(2027, 3, 28, 1, 0, 30, tzinfo=UTC)  # 04:00:30 EEST
    dated(g, day + timedelta(days=1))
    g.cycle(now=before, tz="Europe/Helsinki")
    assert run(g, key, stub, now=before, cfg=HELSINKI) is None
    assert run(g, key, stub, now=after, cfg=HELSINKI) == "sent"
    assert run(g, key, stub, now=after + timedelta(hours=1), cfg=HELSINKI) is None
    (n,) = notices(g.ops)
    assert n["local_day"] == "2027-03-28"


def test_review_m15_autumn_repeated_hour_sends_once(
    g: G, key: ec.EllipticCurvePrivateKey, stub: PushStub
) -> None:
    """2027-10-31 in Helsinki: 04:00 EEST goes back to 03:00 EET, so 03:30 happens twice."""
    on(g.ops, "03:30")
    day = date(2027, 10, 31)
    first = datetime(2027, 10, 31, 0, 30, 30, tzinfo=UTC)  # 03:30:30 EEST
    second = datetime(2027, 10, 31, 1, 30, 30, tzinfo=UTC)  # 03:30:30 EET, the hour again
    dated(g, day + timedelta(days=1))
    g.cycle(now=first, tz="Europe/Helsinki")
    assert run(g, key, stub, now=first - timedelta(minutes=1), cfg=HELSINKI) is None
    assert run(g, key, stub, now=first, cfg=HELSINKI) == "sent"
    assert run(g, key, stub, now=second, cfg=HELSINKI) is None
    assert stub.calls == 1
    (n,) = notices(g.ops)
    assert n["local_day"] == "2027-10-31"
