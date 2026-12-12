"""When the nightly backup runs, and the service that runs it."""

import sqlite3
import sys
import threading
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from clear import __version__
from clear.backup.drill import restore_drill
from clear.backup.run import backup_once
from clear.config import WEEKDAYS, Config
from clear.loops import open_ops
from clear.runs import beat, last_run

SERVICE = "backup"
OVERDUE = timedelta(hours=24)


def _at(day: date, hhmm: str, zone: ZoneInfo) -> datetime:
    hour, minute = (int(p) for p in hhmm.split(":"))
    # fold=0: a time skipped by the clocks going forward lands on the moment they change; a
    # time that happens twice when they go back means its first occurrence.
    return datetime.combine(day, time(hour, minute), tzinfo=zone).astimezone(UTC)


def next_due(now: datetime, backup_time: str, tz: str) -> datetime:
    """The first moment strictly after `now` when the clock in `tz` reads `backup_time`."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    zone = ZoneInfo(tz)
    day = now.astimezone(zone).date()
    due = _at(day, backup_time, zone)
    while due <= now:
        day += timedelta(days=1)
        due = _at(day, backup_time, zone)
    return due


def _say(text: str) -> None:
    print(" ".join(text.split()), file=sys.stderr)


def _beat(ops: sqlite3.Connection, cfg: Config) -> None:
    """A failed heartbeat is reported in one line and retried; it never ends the service."""
    try:
        beat(ops, SERVICE, cfg.cycle_seconds, __version__)
    except Exception as e:
        _say(f"The backup heartbeat could not be recorded ({type(e).__name__}); trying again.")


def _overdue(ops: sqlite3.Connection, now: datetime) -> bool:
    # Only finished `ok` runs count: a run killed half-way has no result (CARRY, Task 7).
    row = last_run(ops, SERVICE, "backup", "ok")
    if row is None or row["finished_at"] is None:
        return True
    finished = datetime.strptime(row["finished_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    return now - finished > OVERDUE


def _backup_then_drill(cfg: Config, target: Path, identity_file: Path, scratch: Path) -> None:
    """One backup, and on `drill_weekday` the drill after it. Failures are recorded runs."""
    try:
        report = backup_once(cfg, target, identity_file, scratch)
        if report.damaged:
            _say(f"Backup {report.set_name} finished; {len(report.damaged)} file(s) were damaged.")
    except Exception as e:
        _say(f"The backup failed: {type(e).__name__}: {e}")
    local_day = datetime.now(UTC).astimezone(ZoneInfo(cfg.timezone)).weekday()
    if WEEKDAYS[local_day] != cfg.drill_weekday:
        return
    try:
        drill = restore_drill(cfg, target, identity_file, scratch)
        if drill.problems:
            _say(f"The restore drill found {len(drill.problems)} problem(s) in {drill.set_name}.")
    except Exception as e:
        _say(f"The restore drill failed: {type(e).__name__}: {e}")


def run_backup_service(
    cfg: Config, target: Path, identity_file: Path, scratch: Path, *, stop: threading.Event
) -> None:
    """Back up now if the last good backup is over 24 hours old, then nightly at backup_time.

    It beats every `cycle_seconds` while it waits, and carries on after any failure.
    """
    ops = open_ops(cfg)
    try:
        _beat(ops, cfg)
        if _overdue(ops, datetime.now(UTC)):
            _backup_then_drill(cfg, target, identity_file, scratch)
            _beat(ops, cfg)
        while not stop.is_set():
            due = next_due(datetime.now(UTC), cfg.backup_time, cfg.timezone)
            while (left := (due - datetime.now(UTC)).total_seconds()) > 0:
                if stop.wait(min(cfg.cycle_seconds, left)):
                    return
                _beat(ops, cfg)
            _backup_then_drill(cfg, target, identity_file, scratch)
            _beat(ops, cfg)
    finally:
        ops.close()
