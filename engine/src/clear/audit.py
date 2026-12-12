"""Append-only, hash-chained audit log (NFR-7.3).

The table has no column that could hold content: only who, why, what and which item.

Known limit: deleting the final rows is not detectable by the chain alone.
"""

import hashlib
import json
import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from clear.db import write_tx

GENESIS = "0" * 64


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _hash(prev_hash: str, fields: list[str | int | None]) -> str:
    body = json.dumps(fields, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256((prev_hash + "\n" + body).encode("utf-8")).hexdigest()


class AuditLog:
    def __init__(self, conn: sqlite3.Connection, service: str) -> None:
        self.conn = conn
        self.service = service

    def append(
        self,
        *,
        actor: str,
        purpose: str,
        op: str,
        item_id: str | None = None,
        digest: str | None = None,
        at: datetime | None = None,
    ) -> int:
        """Add one line and return its seq. `at` is for tests; production never passes it."""
        when = _stamp(at or datetime.now(UTC))
        with write_tx(self.conn):
            last = self.conn.execute(
                "SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            seq, prev_hash = (last["seq"] + 1, last["hash"]) if last else (1, GENESIS)
            row_hash = _hash(
                prev_hash, [seq, when, self.service, actor, purpose, op, item_id, digest]
            )
            self.conn.execute(
                "INSERT INTO audit (seq, at, service, actor, purpose, op, item_id, digest, "
                "prev_hash, hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (seq, when, self.service, actor, purpose, op, item_id, digest, prev_hash, row_hash),
            )
        return seq

    def verify(self) -> int | None:
        """The first bad seq, or None if the chain holds."""
        prev_seq = 0
        prev_hash = GENESIS
        for r in self.conn.execute("SELECT * FROM audit ORDER BY seq"):
            expected = _hash(
                prev_hash,
                [
                    r["seq"],
                    r["at"],
                    r["service"],
                    r["actor"],
                    r["purpose"],
                    r["op"],
                    r["item_id"],
                    r["digest"],
                ],
            )
            if r["seq"] != prev_seq + 1 or r["prev_hash"] != prev_hash or r["hash"] != expected:
                return int(r["seq"])
            prev_seq = r["seq"]
            prev_hash = r["hash"]
        return None

    def on_day(self, day: date, tz: str) -> list[sqlite3.Row]:
        zone = ZoneInfo(tz)
        start = datetime.combine(day, time.min, tzinfo=zone)
        end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
        return self.conn.execute(
            "SELECT * FROM audit WHERE at >= ? AND at < ? ORDER BY seq",
            (_stamp(start), _stamp(end)),
        ).fetchall()
