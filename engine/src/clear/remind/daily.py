"""The daily reminder: at most one calm message a day, from the worker (FR-7.1, FR-7.3, NFR-8).

Each worker cycle calls `run_tests`, then `run_daily`. Once the owner's local reminder time has
come, the day's one `daily` notice is recorded first, in one transaction on ops (the unique
index on its local day makes a second impossible, whatever restarts, second workers or clock
steps happen: Review Focus 1); only then is anything sent, outside any transaction. A day with
nothing newly dated sends nothing (NFR-8.5). After downtime the message is sent only within
CATCH_UP_HOURS of the time; later it is skipped, never sent hours late.

What a message names is fixed in code (`pick`), and what it says is written by code from fixed
sentences and absolute dates (`wording`, FR-20.5, FR-20.16). Under D3 (b) it holds no word from
any item: one plain line with the date. No count, no streak, nothing about absence (FR-20.34,
FR-20.37). Owner-requested test messages are not unsolicited and do not count (FR-7.3).
"""

import json
import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from typing import Final
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.asymmetric import ec

from clear.actions import store
from clear.actions.store import NOTICE_DAYS, day_words, effective_kind, is_late
from clear.audit import AuditLog
from clear.config import Config
from clear.db import write_tx
from clear.remind import push
from clear.remind import settings as reminder
from clear.runs import record_run

__all__ = ["day_words"]

CATCH_UP_HOURS = 4  # after downtime, send only this long after the time
MAX_NAMED = 4  # NFR-8.3
NAMED_AGAIN_DAYS = 14  # NFR-8.4
TITLES: Final = False  # D3 (b): no words from items. Fixed in code, not a setting (SRS 14)
RETRIES = 2  # 429 and 5xx: at most twice more, within the day's window (Review Focus 5)
RETRY_AFTER_MAX_S = 600  # Retry-After honoured up to ten minutes
RETRY_DEFAULT_S = 60
SKIPPED = "the reminder time had passed"  # stopped, or turned on after it (review M10)
NO_PHONE = "no phone has turned them on"
NO_KEY = "no push key"
TITLE = "Clear"
URL = "/#/today"
TEST_BODY = "This is a test message from Clear. Reminders reach this phone."
TITLE_MAX = 120
ACTOR = "worker"

Wait = Callable[[float], bool | None]  # sleeps; True when the worker is stopping


@dataclass(frozen=True)
class Named:
    """One action a message names: the local day it is for, and under D3 (a) its title."""

    day: str  # YYYY-MM-DD
    title: str
    titled: bool  # the owner's own item, or an action the owner accepted: its title may be shown


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _local(now: datetime, tz: str) -> datetime:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(ZoneInfo(tz))


def _time_on(day: date, hhmm: str, tz: str) -> datetime:
    hours, minutes = (int(p) for p in hhmm.split(":"))
    return datetime.combine(day, dtime(hours, minutes), tzinfo=ZoneInfo(tz))


def _has_daily(ops: sqlite3.Connection, day: date) -> bool:
    row = ops.execute(
        "SELECT 1 FROM notice WHERE kind = 'daily' AND local_day = ?", (day.isoformat(),)
    ).fetchone()
    return row is not None


def due(ops: sqlite3.Connection, now: datetime, tz: str) -> bool:
    """On, past the time today, within the catch-up window, and no `daily` notice today yet."""
    r = reminder.load(ops)
    if not r.on:
        return False
    local = _local(now, tz)
    at = _time_on(local.date(), r.time, tz)
    return at <= local < at + timedelta(hours=CATCH_UP_HOURS) and not _has_daily(ops, local.date())


def _day(text: str | None) -> date | None:
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _redated_since(a: sqlite3.Row, named: date) -> bool:
    """The owner dated it again after it was named: a deferral or a start day after that day.
    (Neither can be later than the naming day unless the owner set it afterwards: an action
    deferred past a day is not named that day.)"""
    return any(
        (d := _day(a[col])) is not None and d > named for col in ("deferred_to", "owner_trigger_on")
    )


def _for_day(a: sqlite3.Row, today: date, horizon: date) -> date:
    """The day an action is named for: its due day within the notice days, else today (it
    starts or returns today)."""
    d = _day(a["due_on"])
    return d if d is not None and today <= d <= horizon else today


def _nameable(a: sqlite3.Row, today: date, horizon: date) -> bool:
    if effective_kind(a) == "just_know" or is_late(a, today) or store.deferred_past(a, today):
        return False
    d = _day(a["due_on"])
    trigger = _day(a["owner_trigger_on"] or a["trigger_on"])
    dated = (
        (d is not None and today <= d <= horizon)
        or trigger == today
        or _day(a["deferred_to"]) == today
    )
    if not dated:
        return False
    named = _day(a["notified_on"])
    if named is None:
        return True
    return (today - named).days >= NAMED_AGAIN_DAYS and _redated_since(a, named)


def _picked(holdings: sqlite3.Connection, today: date, notice_days: int) -> list[sqlite3.Row]:
    horizon = today + timedelta(days=notice_days)
    rows = [a for a in store.open_actions(holdings) if _nameable(a, today, horizon)]
    rows.sort(key=lambda a: (_for_day(a, today, horizon), a["id"]))
    return rows[:MAX_NAMED]


def pick(holdings: sqlite3.Connection, today: date, notice_days: int) -> list[str]:
    """The actions a message may name today, soonest first, at most MAX_NAMED (NFR-8.3).

    Open actions only (not proposed, not waiting, not closed or withheld; no risk flag, no
    pending import: FR-16.8), not Just know (FR-18.14), not late, not deferred past today. Due
    within [today, today + notice_days], or starting or returning today. Never named before, or
    named NAMED_AGAIN_DAYS or more ago and dated again by the owner since (NFR-8.4)."""
    return [str(a["id"]) for a in _picked(holdings, today, notice_days)]


def wording(named: list[Named], today: date, tz: str, *, titles: bool) -> dict[str, str]:
    """The message, written by code (FR-20.5). D3 (b): one plain line with the absolute date,
    no word from any item. D3 (a): the titles of the owner's own or accepted actions, one per
    line, each with its date; any other action as a plain line. Never a count (FR-20.34)."""
    days = sorted({n.day for n in named})
    if titles:
        lines = [
            f"{n.title[:TITLE_MAX]}: {day_words(n.day)}"
            if n.titled
            else f"Something in Clear: {day_words(n.day)}"
            for n in named
        ]
        body = "\n".join(lines)
    elif len(days) == 1:
        body = f"Something in Clear is dated for {day_words(days[0])}."
    else:
        body = (
            f"Some things in Clear are dated between {day_words(days[0])} "
            f"and {day_words(days[-1])}."
        )
    return {"title": TITLE, "body": body, "url": URL}


def _named(
    holdings: sqlite3.Connection, rows: list[sqlite3.Row], today: date, notice_days: int, tz: str
) -> list[Named]:
    horizon = today + timedelta(days=notice_days)
    out: list[Named] = []
    for a in rows:
        day = _for_day(a, today, horizon).isoformat()
        if not TITLES:
            out.append(Named(day=day, title="", titled=False))
            continue
        view = store.get(holdings, str(a["id"]), today, tz=tz)
        layer = holdings.execute("SELECT layer FROM item WHERE id = ?", (a["item_id"],)).fetchone()
        accepted = a["next_state"] in ("accepted", "replaced") or a["promoted_by"] == "owner"
        own = layer is not None and layer[0] == "own"
        out.append(
            Named(
                day=day,
                title="" if view is None else view.title,
                titled=view is not None and (own or accepted),
            )
        )
    return out


# --- notices -----------------------------------------------------------------------------------


def _insert(
    ops: sqlite3.Connection,
    now: datetime,
    day: date,
    kind: str,
    outcome: str,
    reason: str | None = None,
) -> str | None:
    """A new notice's id; None when the day already has its daily one (another worker, a
    restart): checked inside the same transaction that records it (FR-7.3)."""
    notice_id = str(uuid.uuid7())
    try:
        with write_tx(ops):
            if kind == "daily" and _has_daily(ops, day):
                return None
            ops.execute(
                "INSERT INTO notice (id, at, local_day, kind, outcome, reason) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (notice_id, _stamp(now), day.isoformat(), kind, outcome, reason),
            )
    except sqlite3.IntegrityError:
        return None
    return notice_id


def _finish(
    ops: sqlite3.Connection,
    ids: list[str],
    outcome: str,
    *,
    reason: str | None = None,
    action_ids: list[str] | None = None,
    sent: int = 0,
    failed: int = 0,
) -> None:
    with write_tx(ops):
        for notice_id in ids:
            ops.execute(
                "UPDATE notice SET outcome = ?, reason = coalesce(?, reason), "
                "action_ids = ?, sent = ?, failed = ? WHERE id = ?",
                (outcome, reason, json.dumps(sorted(action_ids or [])), sent, failed, notice_id),
            )


def want_test(ops: sqlite3.Connection, now: datetime, tz: str) -> None:
    """The owner asked for a test message: a `test` notice `wanted`, unless one already waits.
    The worker sends it within one cycle."""
    with write_tx(ops):
        if ops.execute(
            "SELECT 1 FROM notice WHERE kind = 'test' AND outcome = 'wanted'"
        ).fetchone():
            return
        ops.execute(
            "INSERT INTO notice (id, at, local_day, kind, outcome) "
            "VALUES (?, ?, ?, 'test', 'wanted')",
            (str(uuid.uuid7()), _stamp(now), _local(now, tz).date().isoformat()),
        )


# --- sending -----------------------------------------------------------------------------------


def _record(ops: sqlite3.Connection, sub: sqlite3.Row, sent: push.Sent, now: datetime) -> None:
    """What the push service said, against the subscription: a gone one is dropped (Review
    Focus 5), a refusal is kept with its status; never the endpoint or the answer's body."""
    with write_tx(ops):
        if sent.gone:
            ops.execute("DELETE FROM push_subscription WHERE id = ?", (sub["id"],))
        elif 200 <= sent.status < 300:
            ops.execute(
                "UPDATE push_subscription SET last_ok_at = ?, last_status = ?, failures = 0 "
                "WHERE id = ?",
                (_stamp(now), sent.status, sub["id"]),
            )
        else:
            ops.execute(
                "UPDATE push_subscription SET last_status = ?, failures = failures + 1 "
                "WHERE id = ?",
                (sent.status or None, sub["id"]),
            )


def _send_all(
    ops: sqlite3.Connection,
    payload: bytes,
    key: ec.EllipticCurvePrivateKey,
    client: push.Client,
    cfg: Config,
    now: datetime,
    *,
    topic: str | None,
    until: datetime,
    wait: Wait,
) -> tuple[int, int]:
    """(devices that took it, devices that did not). A 429 or 5xx is tried at most RETRIES
    more times, honouring Retry-After up to RETRY_AFTER_MAX_S, and never past `until`."""
    subs = ops.execute("SELECT * FROM push_subscription ORDER BY id").fetchall()
    ok = failed = 0
    spent = 0.0
    for sub in subs:
        tries = 0
        while True:
            moment = now + timedelta(seconds=spent)
            try:
                sent = push.send(
                    client,
                    sub,
                    payload,
                    key,
                    cfg.push_contact,
                    moment,
                    topic=topic,
                    plain_http_hosts=cfg.push_plain_http_hosts,
                )
            except ValueError:  # an endpoint off the list (the list changed): never sent
                sent = push.Sent(status=0, gone=False, retry=False)
            if not sent.retry or tries >= RETRIES:
                break
            delay = float(min(sent.retry_after or RETRY_DEFAULT_S, RETRY_AFTER_MAX_S))
            if moment + timedelta(seconds=delay) >= until or wait(delay):
                break
            spent += delay
            tries += 1
        _record(ops, sub, sent, now + timedelta(seconds=spent))
        if 200 <= sent.status < 300:
            ok += 1
        else:
            failed += 1
    return ok, failed


def _has_phone(ops: sqlite3.Connection) -> bool:
    return ops.execute("SELECT 1 FROM push_subscription LIMIT 1").fetchone() is not None


def run_daily(
    holdings: sqlite3.Connection,
    ops: sqlite3.Connection,
    audit: AuditLog,
    key: ec.EllipticCurvePrivateKey | None,
    client: push.Client,
    cfg: Config,
    now: datetime,
    *,
    wait: Wait = time.sleep,
    notice_days: int = NOTICE_DAYS,
) -> str | None:
    """Today's daily notice, once its time has come: its outcome ("sent", "failed", "nothing",
    "skipped"), "off" when reminders are off or have no key or phone (nothing recorded), or
    None when there is nothing to do this cycle (before the time, or today's notice already
    recorded)."""
    tz = cfg.timezone
    local = _local(now, tz)
    today = local.date()
    r = reminder.load(ops)
    at = _time_on(today, r.time, tz)
    if local < at or _has_daily(ops, today):
        return None
    if not r.on or key is None or not _has_phone(ops):
        # Off, no push key or no phone: nothing is sent and nothing is recorded, so turning
        # reminders on later the same day, before their time, still gives today's message.
        return "off"
    until = at + timedelta(hours=CATCH_UP_HOURS)
    skipped = local >= until
    notice_id = _insert(
        ops, now, today, "daily", "skipped" if skipped else "wanted", SKIPPED if skipped else None
    )
    if notice_id is None:
        return None
    if skipped:
        with record_run(ops, "worker", "remind", started=now) as run:
            run.result("skipped", reason=SKIPPED)
        return "skipped"
    with record_run(ops, "worker", "remind", started=now) as run:
        rows = _picked(holdings, today, notice_days)
        if not rows:
            _finish(ops, [notice_id], "nothing")  # NFR-8.5: no message
            run.result("nothing")
            return "nothing"
        ids = [str(a["id"]) for a in rows]
        message = wording(_named(holdings, rows, today, notice_days, tz), today, tz, titles=TITLES)
        payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
        sent, failed = _send_all(
            ops, payload, key, client, cfg, now, topic=push.TOPIC, until=until, wait=wait
        )
        outcome = "sent" if sent else "failed"
        if sent:
            with write_tx(holdings):  # named only if at least one device took it (NFR-8.4)
                holdings.executemany(
                    "UPDATE action SET notified_on = ? WHERE id = ?",
                    [(today.isoformat(), i) for i in ids],
                )
            audit.append(actor=ACTOR, purpose="remind", op="push.daily")
        _finish(ops, [notice_id], outcome, action_ids=ids, sent=sent, failed=failed)
        run.result("ok" if sent else "failed", sent=sent, failed=failed)
    return outcome


def run_tests(
    ops: sqlite3.Connection,
    key: ec.EllipticCurvePrivateKey | None,
    client: push.Client,
    cfg: Config,
    now: datetime,
    *,
    wait: Wait = time.sleep,
) -> int:
    """Send the test message the owner asked for, if one waits: how many `test` notices were
    sent (0 or 1). No Topic, so it never replaces the daily message."""
    wanted = [
        str(r["id"])
        for r in ops.execute("SELECT id FROM notice WHERE kind = 'test' AND outcome = 'wanted'")
    ]
    if not wanted:
        return 0
    if key is None:
        _finish(ops, wanted, "off", reason=NO_KEY)
        return 0
    if not _has_phone(ops):
        _finish(ops, wanted, "off", reason=NO_PHONE)
        return 0
    message = {"title": TITLE, "body": TEST_BODY, "url": URL}
    payload = json.dumps(message).encode("utf-8")
    until = now + timedelta(minutes=30)
    sent, failed = _send_all(
        ops, payload, key, client, cfg, now, topic=None, until=until, wait=wait
    )
    _finish(ops, wanted, "sent" if sent else "failed", sent=sent, failed=failed)
    return len(wanted) if sent else 0
