"""Reads of the action space for Today, work-through, actions by kind and the calendar, and the
owner's decisions (Phase 5). No model.

Every read hides withheld actions and any item with a sign of risk, pending or being reverted
(FR-16.8, `_VISIBLE`). Nothing here returns a count (FR-20.34): Today holds at most TODAY_MAX
actions and says only whether there are more. Days are local days in the configured zone; the
caller works out `today` with `local_today` (Review Focus 4).
"""

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final, Literal
from zoneinfo import ZoneInfo

from clear.actions.rules import KIND_WORDS, KINDS, NO_CONSEQUENCE, RULE_WORDS, Kind
from clear.audit import AuditLog
from clear.db import write_tx
from clear.interpret.apply import current_action_proposals, current_readings
from clear.items import _VISIBLE
from clear.layers import Actor

__all__ = ["Actor"]

TODAY_MAX = 4  # FR-20.8, NFR-8.3
NOTICE_DAYS = 3  # D2 (a); (b) sets 1. Fixed in code, not a setting (SRS section 14)
_SHOWN = (
    f"{_VISIBLE} AND a.state != 'withheld' AND NOT EXISTS "  # noqa: S608 - constant
    "(SELECT 1 FROM item_flag f WHERE f.item_id = a.item_id AND f.kind = 'risk')"
)
_SELECT = (
    "SELECT a.*, i.captured_at, o.text AS original_text FROM action a "
    "JOIN item i ON i.id = a.item_id JOIN original o ON o.item_id = a.item_id"
)
_NUMBER_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven"}

DecisionOp = Literal["accept", "replace", "reject", "done", "drop", "defer", "kind", "start_now"]
State = Literal["proposed", "open", "waiting_gate", "wish", "closed", "left"]


class ActionNotFound(LookupError):
    pass


class StaleDecision(Exception):
    """The action changed since the owner saw it (optimistic `version`): refused, not merged."""


class BadDecision(ValueError):
    pass


@dataclass(frozen=True)
class ActionView:
    id: str
    item_id: str
    kind: Kind
    kind_words: str
    title: str
    title_proposed: bool  # shown as "Proposed by Clear" (FR-7.9)
    next_action: str | None
    trigger: str | None
    trigger_on: str | None
    due_on: str | None
    ends_on: str | None
    deferred_to: str | None
    consequence: str | None
    other_party: str | None
    since: str | None  # Waiting on: the local day of the item's capture (FR-18.13, FR-20.16)
    options: tuple[str, ...]
    state: State
    late: bool
    under_way: bool
    quote: str
    quote_source: Literal["original", "reading"]
    why: str
    promoted: Literal["by the date someone else set", "by you", "not yet"]
    reason: str | None
    version: int


@dataclass(frozen=True)
class TodayView:
    line: str  # FR-20.10, FR-20.36
    actions: list[ActionView]  # at most TODAY_MAX
    more: bool  # never a number


@dataclass(frozen=True)
class CalendarDay:
    date: str
    late: bool
    actions: list[ActionView]


@dataclass(frozen=True)
class CalendarView:
    first: str
    last: str
    today: str
    days: list[CalendarDay]  # only days with something
    undated: str | None  # FR-20.12, plan addition 6: where the undated are, never how many


UNDATED: Final = "Actions with no date are on Today and in Actions, not here."


@dataclass(frozen=True)
class Decision:
    op: DecisionOp
    version: int
    next_action: str | None = None
    trigger: str | None = None
    trigger_on: str | None = None
    until: str | None = None
    kind: str | None = None
    reason: str | None = None


# --- days ------------------------------------------------------------------------------------


def local_today(now: datetime, tz: str) -> date:
    """The local day of `now` in the configured zone (Review Focus 4)."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(ZoneInfo(tz)).date()


def day_words(day: str) -> str:
    """'Saturday 2 January 2027': absolute, in words (FR-20.16)."""
    d = date.fromisoformat(day)
    return f"{d.strftime('%A')} {d.day} {d.strftime('%B')} {d.year}"


def local_day(stamp: str, tz: str) -> str:
    """The local day, YYYY-MM-DD, of a UTC stamp in the configured zone."""
    return datetime.fromisoformat(stamp).astimezone(ZoneInfo(tz)).date().isoformat()


def _day(text: str | None) -> date | None:
    if text is None:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


# --- the owner's view of one row -------------------------------------------------------------


def effective_kind(a: sqlite3.Row) -> Kind:
    """The owner's kind if set, else the kind by rule (FR-18.18)."""
    kind: Kind = a["kind_override"] or a["kind"]
    return kind


def _deferred_past(a: sqlite3.Row, today: date) -> bool:
    d = _day(a["deferred_to"])
    return d is not None and d > today


def is_late(a: sqlite3.Row, today: date) -> bool:
    """Open, its due day (a period's last day) before `today`, and not deferred past today. A
    Just know is never late: there is nothing to do."""
    end = _day(a["ends_on"] or a["due_on"])
    return (
        a["state"] == "open"
        and effective_kind(a) != "just_know"
        and end is not None
        and end < today
        and not _deferred_past(a, today)
    )


def _under_way(a: sqlite3.Row, today: date) -> bool:
    start, end = _day(a["due_on"]), _day(a["ends_on"])
    return start is not None and end is not None and start <= today <= end  # FR-20.14


class _Views:
    """Builds views, reading each item's proposals and readings once."""

    def __init__(self, conn: sqlite3.Connection, today: date, tz: str) -> None:
        self.conn, self.today, self.tz = conn, today, tz
        self._proposed: dict[str, dict[str, sqlite3.Row]] = {}
        self._readings: dict[str, dict[str, str]] = {}

    def _proposal(self, a: sqlite3.Row) -> sqlite3.Row | None:
        item_id = a["item_id"]
        if item_id not in self._proposed:
            self._proposed[item_id] = {
                str(r["id"]): r for r in current_action_proposals(self.conn, item_id)
            }
        return self._proposed[item_id].get(a["proposed_action_id"] or "")

    def _reading(self, item_id: str, reading_id: str) -> str | None:
        if item_id not in self._readings:
            self._readings[item_id] = {
                str(r["id"]): str(r["text"]) for r in current_readings(self.conn, item_id)
            }
        return self._readings[item_id].get(reading_id)

    def view(self, a: sqlite3.Row) -> ActionView:
        pa = self._proposal(a)
        kind = effective_kind(a)
        quote, quote_source = "", "original"
        if pa is not None:
            if pa["reading_id"] is None:
                source = a["original_text"]
            else:
                source, quote_source = self._reading(a["item_id"], pa["reading_id"]), "reading"
            quote = (source or "")[pa["span_start"] : pa["span_end"]]
        proposed_step = None if pa is None else pa["action"]
        title = a["next_action"] or proposed_step or quote
        consequence = None if pa is None else pa["consequence"]
        if kind == "must_do" and consequence is None:
            consequence = NO_CONSEQUENCE  # plan addition 3: the gap is shown, not hidden
        words = json.loads(a["rule_words"])
        why = f"Rule '{RULE_WORDS.get(a['rule'], a['rule'])}'"
        why += " on the words: " + ", ".join(f"'{w}'" for w in words) if words else "."
        if a["kind_override"]:
            why = f"You chose {KIND_WORDS[kind]}. By rule it was {KIND_WORDS[a['kind']]}: {why}"
        promoted: Literal["by the date someone else set", "by you", "not yet"] = (
            "by the date someone else set"
            if a["promoted_by"] == "external_rule"
            else "by you"
            if a["promoted_by"] == "owner"
            else "not yet"
        )
        options = json.loads(pa["options"]) if pa is not None and pa["options"] else []
        return ActionView(
            id=a["id"],
            item_id=a["item_id"],
            kind=kind,
            kind_words=KIND_WORDS[kind],
            title=title,
            # Clear's own step, not yet the owner's; a quote standing in for a title is not one.
            title_proposed=a["next_action"] is None
            and proposed_step is not None
            and a["next_state"] == "proposed",
            next_action=a["next_action"],
            trigger=a["trigger"] or (None if pa is None else pa["trigger"]),
            trigger_on=a["owner_trigger_on"] or a["trigger_on"],
            due_on=a["due_on"],
            ends_on=a["ends_on"],
            deferred_to=a["deferred_to"],
            consequence=consequence,
            other_party=None if pa is None else pa["other_party"],
            since=local_day(a["captured_at"], self.tz) if kind == "waiting_on" else None,
            options=tuple(str(o) for o in options),
            state=a["state"],
            late=is_late(a, self.today),
            under_way=_under_way(a, self.today),
            quote=quote,
            quote_source=quote_source,  # type: ignore[arg-type]
            why=why,
            promoted=promoted,
            reason=a["reason"],
            version=int(a["version"]),
        )


def _rows(conn: sqlite3.Connection, where: str, args: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    return conn.execute(
        f"{_SELECT} WHERE {_SHOWN} AND {where} ORDER BY a.id",  # noqa: S608 - constants
        args,
    ).fetchall()


def get(
    conn: sqlite3.Connection, action_id: str, today: date, *, tz: str = "UTC"
) -> ActionView | None:
    """One action with its why; None if it is not there or not shown."""
    rows = _rows(conn, "a.id = ?", (action_id,))
    return _Views(conn, today, tz).view(rows[0]) if rows else None


def for_item(
    conn: sqlite3.Connection, item_id: str, today: date, *, tz: str = "UTC"
) -> list[ActionView]:
    """Every action of an item, wishes and closed ones included (FR-18.11: visible on its item)."""
    views = _Views(conn, today, tz)
    return [views.view(a) for a in _rows(conn, "a.item_id = ?", (item_id,))]


def open_actions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Open actions that are shown: not withheld, no risk flag, no pending import (the daily
    reminder's candidates, Phase 5 Task 5)."""
    return _rows(conn, "a.state = 'open'")


def deferred_past(a: sqlite3.Row, today: date) -> bool:
    """Deferred to a day after `today`."""
    return _deferred_past(a, today)


# --- Today and work-through ------------------------------------------------------------------


def _actionable(conn: sqlite3.Connection, today: date) -> list[sqlite3.Row]:
    """Open and proposed actions, Just know aside (calendar only, plan addition 8), none
    deferred past today."""
    rows = _rows(conn, "a.state IN ('open', 'proposed')")
    return [a for a in rows if effective_kind(a) != "just_know" and not _deferred_past(a, today)]


def _due_key(a: sqlite3.Row) -> tuple[str, str]:
    return (a["due_on"] or "9999-12-31", a["id"])


def _in_order(rows: list[sqlite3.Row], today: date) -> list[list[sqlite3.Row]]:
    """Late (oldest due first), then dated open ones (soonest first), then proposals, then the
    rest (FR-7.8, FR-20.9)."""
    late = sorted((a for a in rows if is_late(a, today)), key=_due_key)
    dated = sorted(
        (a for a in rows if a["state"] == "open" and a["due_on"] and not is_late(a, today)),
        key=_due_key,
    )
    proposals = sorted((a for a in rows if a["state"] == "proposed"), key=_due_key)
    rest = [a for a in rows if a["state"] == "open" and not a["due_on"]]
    return [late, dated, proposals, rest]


def today_view(
    conn: sqlite3.Connection, today: date, *, notice_days: int = NOTICE_DAYS, tz: str = "UTC"
) -> TodayView:
    """What is late, due within `notice_days`, deferred to today, starting today or under way,
    then proposals while there is room; at most TODAY_MAX (FR-7.4, FR-20.8)."""
    rows = _actionable(conn, today)
    horizon = today + timedelta(days=notice_days)

    def wanted(a: sqlite3.Row) -> bool:
        due, trigger = _day(a["due_on"]), _day(a["owner_trigger_on"] or a["trigger_on"])
        return (
            is_late(a, today)
            or (due is not None and today <= due <= horizon)
            or _day(a["deferred_to"]) == today
            or trigger == today
            or _under_way(a, today)
        )

    late, dated, proposals, _ = _in_order(rows, today)
    opened = [a for a in rows if a["state"] == "open" and wanted(a)]
    first = [a for a in late + dated if a in opened]
    first += [a for a in opened if a not in first]
    # A proposal whose last day has passed (an old bill read late) waits on its item and in the
    # work-through; it never fills Today (review I3).
    proposals = [a for a in proposals if (_day(a["ends_on"] or a["due_on"]) or today) >= today]
    chosen = first + proposals
    views = _Views(conn, today, tz)
    shown = [views.view(a) for a in chosen[:TODAY_MAX]]
    lead = next((v for v in shown if v.state == "open"), None)
    if lead is None and shown:
        line = "Clear has something for you to look at."  # proposals only (review M1)
    elif lead is None:
        words = _NUMBER_WORDS.get(notice_days, str(notice_days))
        line = f"Nothing is due in the next {words} days."
    elif lead.due_on:
        line = f"Next: {lead.title} by {day_words(lead.due_on)}."
    else:
        line = f"Next: {lead.title}."
    return TodayView(line=line, actions=shown, more=len(chosen) > TODAY_MAX)


def next_to_work(
    conn: sqlite3.Connection, today: date, after: str | None, *, tz: str = "UTC"
) -> ActionView | None:
    """The one to go through after `after` (FR-7.8, FR-20.9): late, then due, then proposals,
    then the rest. One at a time; None when nothing else is left."""
    ordered = [a for group in _in_order(_actionable(conn, today), today) for a in group]
    ids = [a["id"] for a in ordered]
    if after in ids:
        ordered = ordered[ids.index(after) + 1 :]
    return _Views(conn, today, tz).view(ordered[0]) if ordered else None


def by_kind(
    conn: sqlite3.Connection,
    kind: Kind,
    today: date,
    *,
    before: str | None,
    limit: int,
    tz: str = "UTC",
) -> list[ActionView]:
    """Open and proposed actions of one kind, newest first, `limit` at a time (FR-7.2)."""
    rows = [
        a
        for a in _rows(
            conn, "a.state IN ('open', 'proposed') AND (? IS NULL OR a.id < ?)", (before, before)
        )
        if effective_kind(a) == kind
    ]
    rows.sort(key=lambda a: a["id"], reverse=True)
    views = _Views(conn, today, tz)
    return [views.view(a) for a in rows[:limit]]


def calendar(
    conn: sqlite3.Connection, first: date, last: date, today: date, *, tz: str = "UTC"
) -> CalendarView:
    """The days from `first` to `last` that hold an open or proposed action, Just know
    included; a period on each of its days, a deferred action on the day it returns."""
    views = _Views(conn, today, tz)
    days: dict[date, list[ActionView]] = {}
    undated = False
    for a in _rows(conn, "a.state IN ('open', 'proposed')"):
        # A deferral counts while its day has not passed; then the due day again (review M5).
        deferred = _day(a["deferred_to"])
        deferred = deferred if deferred is not None and deferred >= today else None
        start = deferred or _day(a["due_on"])
        if start is None:
            undated = True
            continue
        end = _day(a["ends_on"]) if deferred is None else None
        end = end if end is not None and end >= start else start
        view: ActionView | None = None
        d = max(start, first)
        while d <= min(end, last):
            view = view or views.view(a)
            days.setdefault(d, []).append(view)
            d += timedelta(days=1)
    return CalendarView(
        first=first.isoformat(),
        last=last.isoformat(),
        today=today.isoformat(),
        days=[
            CalendarDay(d.isoformat(), any(v.late for v in days[d]), days[d]) for d in sorted(days)
        ],
        undated=UNDATED if undated else None,
    )


# --- the owner's decisions -------------------------------------------------------------------


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _text(value: str | None, what: str) -> str:
    text = " ".join((value or "").split())
    if not text:
        raise BadDecision(f"{what} is needed")
    return text


def _changes(a: sqlite3.Row, d: Decision, today: date) -> dict[str, object]:
    """The columns a decision writes, exactly what a hand edit would (FR-20.7)."""
    state, not_yet = a["state"], a["state"] in ("proposed", "wish", "waiting_gate")
    closed_at = _stamp()
    if d.op in ("accept", "replace", "defer", "kind", "start_now") and state in ("closed", "left"):
        raise BadDecision("that action is no longer open")
    if d.op == "accept":
        out: dict[str, object] = {
            "next_state": "accepted" if a["next_state"] != "replaced" else "replaced"
        }
        return out | ({"state": "open", "promoted_by": "owner"} if not_yet else {})
    if d.op == "replace":
        on = _day(d.trigger_on) if d.trigger_on else None
        if d.trigger_on and on is None:
            raise BadDecision("the start day is not a real day")
        out = {
            "next_action": _text(d.next_action, "the next action"),
            "trigger": " ".join(d.trigger.split()) if d.trigger else None,
            "owner_trigger_on": None if on is None else on.isoformat(),
            "next_state": "replaced",
        }
        return out | ({"state": "open", "promoted_by": "owner"} if not_yet else {})
    if d.op == "reject":
        if state == "closed":
            raise BadDecision("that action is already closed")
        reason = " ".join(d.reason.split()) if d.reason else None
        return {"state": "closed", "outcome": "rejected", "reason": reason, "closed_at": closed_at}
    if d.op == "done":
        if state == "closed":
            raise BadDecision("that action is already closed")
        return {"state": "closed", "outcome": "done", "closed_at": closed_at}
    if d.op == "drop":
        if state == "closed":
            raise BadDecision("that action is already closed")
        reason = _text(d.reason, "a reason")  # FR-18.6
        return {"state": "closed", "outcome": "dropped", "reason": reason, "closed_at": closed_at}
    if d.op == "defer":
        until = _day(d.until)
        if until is None or until <= today:
            raise BadDecision("a deferral must be to a day after today")  # Review Focus 4
        return {"deferred_to": until.isoformat()}
    if d.op == "kind":
        if d.kind not in KINDS:
            raise BadDecision("that is not one of the six kinds")
        return {"kind_override": d.kind}
    if d.op == "start_now":
        if state != "waiting_gate":
            raise BadDecision("only an action waiting on something can start now")
        # The owner's start: a proposal from today; the gate never puts it back (FR-18.5).
        return {"state": "proposed", "owner_trigger_on": today.isoformat()}
    raise BadDecision("unknown decision")


def decide(
    conn: sqlite3.Connection,
    audit: AuditLog,
    action_id: str,
    d: Decision,
    actor: Actor,
    today: date,
    *,
    tz: str = "UTC",
) -> ActionView:
    """Apply one owner decision if the action still holds `d.version`; one `change` row
    (mechanism code) and one audit line `action.<op>`, purpose owner, no content."""
    row = conn.execute("SELECT item_id FROM action WHERE id = ?", (action_id,)).fetchone()
    if row is None:
        raise ActionNotFound(action_id)
    audit.append(actor=actor.name, purpose="owner", op=f"action.{d.op}", item_id=row["item_id"])
    with write_tx(conn):
        rows = _rows(conn, "a.id = ?", (action_id,))
        if not rows:
            raise ActionNotFound(action_id)
        a = rows[0]
        if int(a["version"]) != d.version:
            raise StaleDecision(action_id)
        cols = _changes(a, d, today)
        sets = ", ".join(f"{c} = ?" for c in cols)
        conn.execute(
            f"UPDATE action SET {sets}, updated_at = ?, version = version + 1 WHERE id = ?",  # noqa: S608
            (*cols.values(), _stamp(), action_id),
        )
        conn.execute(
            "INSERT INTO change (id, at, actor, op, item_id, mechanism, proposal_id, digest) "
            "VALUES (?, ?, ?, ?, ?, 'code', ?, NULL)",
            (
                str(uuid.uuid7()),
                _stamp(),
                actor.name,
                f"action.{d.op}",
                a["item_id"],
                a["source_version"],
            ),
        )
    view = get(conn, action_id, today, tz=tz)
    if view is None:
        raise ActionNotFound(action_id)
    return view
