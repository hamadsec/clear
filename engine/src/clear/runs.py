"""Run history, heartbeats and computed service status (FR-21.4, FR-21.5).

`detail` holds counts and error text, never content. An idle cycle writes only a heartbeat.
"""

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from clear.db import write_tx

Result = Literal["ok", "failed", "skipped", "nothing"]
State = Literal["running", "stopped", "never started"]

SERVICES = ("api", "worker", "connector-gmail", "backup")


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _json(detail: dict[str, Any]) -> str:
    return json.dumps(detail, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


class RunHandle:
    def __init__(self, run_id: str) -> None:
        self.id = run_id
        self._result: Result | None = None
        self._detail: dict[str, Any] = {}
        self.cost_usd: float | None = None  # what the run spent on model calls, if any

    def result(self, result: Result, **detail: Any) -> None:
        self._result = result
        self._detail = detail


@contextmanager
def record_run(
    conn: sqlite3.Connection, service: str, kind: str, *, started: datetime | None = None
) -> Iterator[RunHandle]:
    """Write the run row now and finish it on exit; no transaction is open during the body.
    `started`: when the work began, for a run recorded once its work is done (the worker's
    interpretation cycle records a run only when the cycle did something)."""
    handle = RunHandle(str(uuid.uuid7()))
    with write_tx(conn):
        conn.execute(
            "INSERT INTO run (id, service, kind, started_at) VALUES (?, ?, ?, ?)",
            (handle.id, service, kind, _stamp(started or datetime.now(UTC))),
        )
    body_error: BaseException | None = None
    try:
        yield handle
    except BaseException as exc:
        body_error = exc
        handle._result = "failed"
        handle._detail = {**handle._detail, "error": f"{type(exc).__name__}: {exc}"}
    if handle._result is None:
        handle._result = "failed"
        handle._detail = {"error": "no result recorded"}
    try:
        _finish(conn, handle)
    except Exception as recording_error:
        if body_error is None:
            raise
        body_error.add_note(f"the run could not be recorded: {recording_error}")
    if body_error is not None:
        raise body_error


def _finish(conn: sqlite3.Connection, handle: RunHandle) -> None:
    for attempt in (1, 2):
        try:
            with write_tx(conn):
                conn.execute(
                    "UPDATE run SET finished_at = ?, result = ?, detail = ?, cost_usd = ? "
                    "WHERE id = ?",
                    (
                        _stamp(datetime.now(UTC)),
                        handle._result,
                        _json(handle._detail) if handle._detail else None,
                        handle.cost_usd,
                        handle.id,
                    ),
                )
            return
        except Exception:
            if attempt == 2:
                raise


def beat(
    conn: sqlite3.Connection,
    service: str,
    interval_seconds: int,
    version: str,
    *,
    at: datetime | None = None,
) -> None:
    """Record that the service is alive. `at` is for tests; production never passes it."""
    when = _stamp(at or datetime.now(UTC))
    with write_tx(conn):
        conn.execute(
            "INSERT INTO heartbeat (service, at, interval_seconds, version) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (service) DO UPDATE SET at = excluded.at, "
            "interval_seconds = excluded.interval_seconds, version = excluded.version",
            (service, when, interval_seconds, version),
        )


@dataclass(frozen=True)
class ServiceStatus:
    service: str
    state: State
    last_beat: str | None
    version: str | None


def status(conn: sqlite3.Connection, now: datetime) -> list[ServiceStatus]:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    rows = {r["service"]: r for r in conn.execute("SELECT * FROM heartbeat")}
    out: list[ServiceStatus] = []
    for name in SERVICES:
        row = rows.get(name)
        if row is None:
            out.append(ServiceStatus(name, "never started", None, None))
            continue
        beat_time = datetime.strptime(row["at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        alive = now - beat_time <= timedelta(seconds=3 * row["interval_seconds"])
        state: State = "running" if alive else "stopped"
        out.append(ServiceStatus(name, state, row["at"], row["version"]))
    return out


def runs_on_day(conn: sqlite3.Connection, day: date, tz: str) -> list[sqlite3.Row]:
    zone = ZoneInfo(tz)
    start = datetime.combine(day, time.min, tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
    return conn.execute(
        "SELECT * FROM run WHERE started_at >= ? AND started_at < ? ORDER BY started_at, id",
        (_stamp(start), _stamp(end)),
    ).fetchall()


def last_run(
    conn: sqlite3.Connection, service: str, kind: str, result: Result | None = None
) -> sqlite3.Row | None:
    sql = "SELECT * FROM run WHERE service = ? AND kind = ?"
    args: list[str] = [service, kind]
    if result is not None:
        sql += " AND result = ?"
        args.append(result)
    row: sqlite3.Row | None = conn.execute(
        sql + " ORDER BY started_at DESC, id DESC LIMIT 1", args
    ).fetchone()
    return row
