"""What the owner sees of interpretation (Task 9): one item's interpretation, the state of the
whole, the worker's status and the share of judgement over a period.

The api and the owner's commands read through here. Nothing here calls a model, and only the
worker can see the key files: what it found is read back from its last run's detail (carry 1).
Facts and readings are read only through `current_facts` / `current_readings` (carry 4), and an
item whose import is pending or being reverted is not shown at all. No proposal body is ever
returned: it is the model's reply as received and may hold quotes of a sign of risk.
"""

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from clear.interpret.apply import current_facts, current_readings
from clear.interpret.settings import (
    KEY_SLOTS,
    LOOP_POINTS,
    POINTS,
    InterpretSettings,
    load_settings,
)
from clear.items import _VISIBLE  # the one rule for which items readers may see
from clear.runs import last_run

LOCKED = "locked: never sent to AI"
NOT_STARTED = "not started"
RUNNING = "running"
IDLE = "idle"
ALL_OFF = "off: every reading point is switched off"
SETTINGS_DAMAGED = "paused: a stored setting is damaged; save the settings to repair it"
SETTINGS_UNREADABLE = (
    "paused: the moment interpretation starts from is missing or damaged; restart the api to "
    "repair it"
)
STATES = ("held", "waiting", "done", "nothing_to_read", "failed")

_FACT_COLUMNS = (
    "id",
    "type",
    "value",
    "iso_date",
    "amount",
    "currency",
    "span_start",
    "span_end",
    "reading_id",
    "proposal_id",
    "confidence",
    "language",
    "model",
    "derived_at",
)
_READING_COLUMNS = (
    "id",
    "kind",
    "mechanism",
    "model",
    "provider",
    "confidence",
    "language",
    "pages",
    "text",
    "created_at",
)


def locked_view(item_id: str) -> dict[str, Any]:
    """A locked item has no interpretation and says only that (FR-19.5). The caller, which
    alone opens the locked store, decides an item is locked; nothing here can read it."""
    return {
        "item_id": item_id,
        "state": LOCKED,
        "reason": None,
        "language": None,
        "readings": [],
        "facts": [],
        "proposals": [],
        "flags": [],
    }


def item_interpretation(holdings: sqlite3.Connection, item_id: str) -> dict[str, Any] | None:
    """A holdings item's interpretation, or None if there is no such item for a reader (gone,
    or its import pending or being reverted)."""
    item = holdings.execute(
        f"SELECT i.layer FROM item i WHERE i.id = ? AND {_VISIBLE}",  # noqa: S608
        (item_id,),
    ).fetchone()
    if item is None:
        return None
    if item["layer"] == "locked":  # never in holdings; a second fence all the same
        return locked_view(item_id)
    state = holdings.execute(
        "SELECT status, reason FROM interpret_state WHERE item_id = ?", (item_id,)
    ).fetchone()
    proposals = holdings.execute(
        "SELECT id, chunk, reading_id, status, reason, model, provider, language, created_at "
        "FROM proposal WHERE item_id = ? ORDER BY created_at, id",
        (item_id,),
    ).fetchall()
    # FR-3.8 via pre-flight F9: the item's language is that of its newest applied chunk 0.
    language = next(
        (
            p["language"]
            for p in reversed(proposals)
            if p["status"] == "applied" and p["chunk"] == 0 and p["language"]
        ),
        None,
    )
    flags = holdings.execute(
        "SELECT kind, source, at, seen_at FROM item_flag WHERE item_id = ? ORDER BY at, kind",
        (item_id,),
    ).fetchall()
    return {
        "item_id": item_id,
        "state": NOT_STARTED if state is None else state["status"],
        "reason": None if state is None else state["reason"],
        "language": language,
        "readings": [
            {c: r[c] for c in _READING_COLUMNS} | {"derived": True}
            for r in current_readings(holdings, item_id)
        ],
        "facts": [
            {c: f[c] for c in _FACT_COLUMNS} | {"derived": True}
            for f in current_facts(holdings, item_id)
        ],
        "proposals": [dict(p) for p in proposals],
        "flags": [
            {
                "kind": f["kind"],
                "source": f["source"],
                "at": f["at"],
                "seen": f["seen_at"] is not None,
            }
            for f in flags
        ],
    }


def state_counts(holdings: sqlite3.Connection) -> dict[str, int]:
    """Items by interpretation state; pending import items are not counted."""
    counts = dict.fromkeys(STATES, 0)
    rows = holdings.execute(
        "SELECT s.status, count(*) AS n FROM interpret_state s "  # noqa: S608
        f"JOIN item i ON i.id = s.item_id WHERE {_VISIBLE} GROUP BY s.status"
    ).fetchall()
    for r in rows:
        counts[r["status"]] = int(r["n"])
    return counts


def worker_report(ops: sqlite3.Connection) -> tuple[str | None, list[str]]:
    """The worker's status and problems as its last interpretation run recorded them
    (carry 1): plain sentences, never a key byte. (None, []) before the first such run."""
    row = last_run(ops, "worker", "interpret")
    if row is None or not row["detail"]:
        return None, []
    try:
        detail = json.loads(row["detail"])
    except ValueError:
        return None, []
    if not isinstance(detail, dict):
        return None, []
    status = detail.get("status")
    problems = detail.get("problems")
    return (
        status if isinstance(status, str) else None,
        [p for p in problems if isinstance(p, str)] if isinstance(problems, list) else [],
    )


def status_line(
    holdings: sqlite3.Connection, ops: sqlite3.Connection, now: datetime | None = None
) -> str:
    """What interpretation is doing, in plain words (final review I2):

    - "paused: …" when the settings cannot be read, or one of them is damaged (each fails
      closed, so nothing would be read whatever the items' states);
    - the worker's own "off: …" or "paused: …", as its last run recorded it;
    - "off: every reading point is switched off";
    - "running" only while an item is due to be read now;
    - "waiting: …" while items wait only for a later try (a day for a point that is off or a
      model refused, or a backoff);
    - "idle" when nothing waits."""
    try:
        s = load_settings(ops)
    except RuntimeError:
        return SETTINGS_UNREADABLE
    if s.damaged:
        return SETTINGS_DAMAGED
    status, _ = worker_report(ops)
    if status is not None and status.startswith(("off:", "paused:")):
        return status
    if not any(s.points[p].enabled for p in LOOP_POINTS):
        return ALL_OFF
    when = _stamp(now or datetime.now(UTC))
    row = holdings.execute(
        "SELECT count(*) AS n, "  # noqa: S608
        "coalesce(sum(s.next_try_at IS NULL OR s.next_try_at <= ?), 0) AS due "
        "FROM interpret_state s JOIN item i ON i.id = s.item_id "
        f"WHERE s.status = 'waiting' AND {_VISIBLE} AND i.layer != 'locked'",
        (when,),
    ).fetchone()
    waiting, due = int(row["n"]), int(row["due"])
    if due:
        return RUNNING
    if waiting:
        items = "1 item is" if waiting == 1 else f"{waiting:,} items are"
        return f"waiting: {items} tried again later; nothing is due now"
    return IDLE


def key_slots(ops: sqlite3.Connection) -> dict[str, str]:
    """Each key slot's state as the worker last found it; 'unknown' before it looked."""
    states = {r["key_slot"]: r["state"] for r in ops.execute("SELECT * FROM key_status")}
    return {slot: str(states.get(slot, "unknown")) for slot in KEY_SLOTS}


def last_error_kind(ops: sqlite3.Connection) -> str | None:
    """The kind of the newest model call that did not succeed: a kind name, never text."""
    row = ops.execute(
        "SELECT error_class FROM model_call WHERE outcome != 'ok' AND error_class IS NOT NULL "
        "ORDER BY at DESC, rowid DESC LIMIT 1"
    ).fetchone()
    return None if row is None else str(row["error_class"])


def points_view(s: InterpretSettings) -> dict[str, dict[str, Any]]:
    return {
        p: {
            "model": s.points[p].model,
            "scan_model": s.points[p].scan_model,
            "key_slot": s.points[p].key_slot,
            "enabled": s.points[p].enabled,
        }
        for p in POINTS
    }


def changes_summary(
    holdings: sqlite3.Connection, start: datetime | None, end: datetime | None
) -> dict[str, Any]:
    """CON-5.14: the holdings' change rows in [start, end), by operation and mechanism, every
    operation counted (carry 3). A pending import item's rows are left out."""
    where = [
        "NOT EXISTS (SELECT 1 FROM item i WHERE i.id = c.item_id AND NOT "  # noqa: S608
        f"{_VISIBLE})"
    ]
    args: list[str] = []
    if start is not None:
        where.append("c.at >= ?")
        args.append(_stamp(start))
    if end is not None:
        where.append("c.at < ?")
        args.append(_stamp(end))
    rows = holdings.execute(
        "SELECT c.op, c.mechanism, count(*) AS n FROM change c "  # noqa: S608
        f"WHERE {' AND '.join(where)} GROUP BY c.op, c.mechanism ORDER BY c.op, c.mechanism",
        args,
    ).fetchall()
    by_op = [{"op": r["op"], "mechanism": r["mechanism"], "count": int(r["n"])} for r in rows]
    code = sum(o["count"] for o in by_op if o["mechanism"] == "code")
    judgement = sum(o["count"] for o in by_op if o["mechanism"] == "judgement")
    total = code + judgement
    return {
        "code": code,
        "judgement": judgement,
        "judgement_share": judgement / total if total else None,
        "by_op": by_op,
    }


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def proposal_status(holdings: sqlite3.Connection, proposal_id: str) -> str | None:
    """A proposal's status, or None if it or its item is gone, or the item's import is
    pending or being reverted."""
    row = holdings.execute(
        "SELECT p.status FROM proposal p JOIN item i ON i.id = p.item_id "  # noqa: S608
        f"WHERE p.id = ? AND {_VISIBLE}",
        (proposal_id,),
    ).fetchone()
    return None if row is None else str(row["status"])
