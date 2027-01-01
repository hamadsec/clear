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


def public_key(ops: sqlite3.Connection) -> str | None:
    """The push key's public half, as the worker wrote it at its start; None without a key."""
    value = _value(ops, K_PUBLIC_KEY)
    return value if isinstance(value, str) and value else None


def set_public_key(ops: sqlite3.Connection, public: str | None) -> None:
    """The worker, at its start: the public key of its push key, or none when it has none."""
    with write_tx(ops):
        if public is None:
            ops.execute("DELETE FROM setting WHERE key = ?", (K_PUBLIC_KEY,))
        else:
            ops.execute(
                "INSERT INTO setting (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (K_PUBLIC_KEY, json.dumps(public)),
            )


def status_line(ops: sqlite3.Connection) -> str:
    """Why a reminder would or would not arrive, in words, never a count (GET /v1/status)."""
    r = load(ops)
    if not r.on:
        return "off"
    if public_key(ops) is None:
        return "no push key"
    statuses = [row[0] for row in ops.execute("SELECT last_status FROM push_subscription")]
    if not statuses:
        return "no phone has turned them on"
    # Every phone's last answer a refusal (a 4xx other than "too many"; 404 and 410 drop the
    # phone instead): the owner should know the reminder is not arriving.
    if all(s is not None and 400 <= s < 500 and s != 429 for s in statuses):
        return "the phone refused the last reminder"
    return f"on at {r.time}"
