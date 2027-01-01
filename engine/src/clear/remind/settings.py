"""The reminder's two settings, on/off and the local time (NFR-8.6), in the ops `setting` table.

Only these two are settings: the notice window and the kinds are fixed in code (SRS section 14).
The values are JSON, as ops/0005_remind.sql writes them: `remind.on` false until the owner turns
it on, `remind.time` "08:00" (D2), a local time in the configured zone.
"""

import json
import re
import sqlite3
from dataclasses import dataclass

from clear.db import write_tx

K_ON = "remind.on"
K_TIME = "remind.time"
K_PUBLIC_KEY = "push.public_key"  # written by the worker at its start (Task 5)
DEFAULT_TIME = "08:00"
TIME = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")  # HH:MM, 00:00 to 23:59


@dataclass(frozen=True)
class Reminder:
    on: bool
    time: str


def _value(ops: sqlite3.Connection, key: str) -> object:
    row = ops.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row[0])
    except ValueError:
        return None


def load(ops: sqlite3.Connection) -> Reminder:
    """The stored settings; a missing or damaged value reads as its default (off, 08:00), so a
    damaged setting never turns the reminder on."""
    on, time = _value(ops, K_ON), _value(ops, K_TIME)
    return Reminder(
        on=on is True,
        time=time if isinstance(time, str) and TIME.match(time) else DEFAULT_TIME,
    )


def save(ops: sqlite3.Connection, r: Reminder) -> None:
    if not TIME.match(r.time):
        raise ValueError("the time must be HH:MM, from 00:00 to 23:59")
    with write_tx(ops):
        for key, value in ((K_ON, r.on), (K_TIME, r.time)):
            ops.execute(
                "INSERT INTO setting (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )


def _has_table(ops: sqlite3.Connection, name: str) -> bool:
    row = ops.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def status_line(ops: sqlite3.Connection) -> str:
    """Why a reminder would or would not arrive, in words, never a count (GET /v1/status)."""
    r = load(ops)
    if not r.on:
        return "off"
    if not _value(ops, K_PUBLIC_KEY):
        return "no push key"
    # push_subscription comes with Task 5's half of ops/0005_remind.sql.
    if not _has_table(ops, "push_subscription") or (
        ops.execute("SELECT 1 FROM push_subscription LIMIT 1").fetchone() is None
    ):
        return "no phone has turned them on"
    return f"on at {r.time}"
