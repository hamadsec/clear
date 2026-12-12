import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from clear.backup.schedule import next_due, run_backup_service
from clear.config import WEEKDAYS
from clear.runs import last_run
from tests.unit.backup_helpers import Installation


def dt(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def test_next_due() -> None:
    tz = "Europe/Helsinki"
    assert next_due(dt("2027-01-10T00:30:00Z"), "03:00", tz) == dt("2027-01-10T01:00:00Z")
    assert next_due(dt("2027-01-10T01:00:00Z"), "03:00", tz) == dt("2027-01-11T01:00:00Z")
    # the clocks change at 03:00 that night
    assert next_due(dt("2027-03-27T23:30:00Z"), "03:00", tz) == dt("2027-03-28T01:00:00Z")


def test_next_due_autumn_takes_the_first_of_the_two_times() -> None:
    # 2027-10-31: Helsinki clocks go from 04:00 back to 03:00, so 03:30 happens twice.
    assert next_due(dt("2027-10-30T12:00:00Z"), "03:30", "Europe/Helsinki") == dt(
        "2027-10-31T00:30:00Z"
    )


def wait_for(pred: Callable[[], bool], timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError("condition not met in time")


def _runs(inst: Installation, kind: str) -> list[str]:
    ops = inst.ops()
    try:
        return [
            r["result"]
            for r in ops.execute(
                "SELECT result FROM run WHERE service = 'backup' AND kind = ? ORDER BY started_at",
                (kind,),
            )
        ]
    finally:
        ops.close()


def _beat_at(inst: Installation) -> str | None:
    ops = inst.ops()
    try:
        row = ops.execute("SELECT at FROM heartbeat WHERE service = 'backup'").fetchone()
        return None if row is None else str(row["at"])
    finally:
        ops.close()


def _start(inst: Installation, target: Path) -> tuple[threading.Thread, threading.Event]:
    stop = threading.Event()
    t = threading.Thread(
        target=run_backup_service,
        args=(inst.cfg, target, inst.ident, inst.scratch),
        kwargs={"stop": stop},
    )
    t.start()
    return t, stop


def _wait_for_a_new_beat(inst: Installation, seen: str | None) -> None:
    wait_for(lambda: _beat_at(inst) not in (None, seen))


def _wait_for_two_more_beats(inst: Installation) -> None:
    for _ in range(2):
        _wait_for_a_new_beat(inst, _beat_at(inst))


def test_missed_backup_runs_at_start(installation: Installation, target: Path) -> None:
    i = installation
    today = WEEKDAYS[datetime.now(UTC).weekday()]
    i.cfg = replace(i.cfg, timezone="UTC", drill_weekday=today)
    t, stop = _start(i, target)
    try:
        wait_for(lambda: _runs(i, "backup") == ["ok"] and _runs(i, "restore_drill") == ["ok"])
        _wait_for_two_more_beats(i)
    finally:
        stop.set()
        t.join(10)
    assert not t.is_alive()
    assert _runs(i, "backup") == ["ok"]

    # A good backup less than 24 hours old: no backup at start.
    t, stop = _start(i, target)
    try:
        _wait_for_two_more_beats(i)
    finally:
        stop.set()
        t.join(10)
    assert not t.is_alive()
    assert _runs(i, "backup") == ["ok"]


def test_target_full_or_gone_is_a_failed_run(installation: Installation, tmp_path: Path) -> None:
    i = installation
    read_only = tmp_path / "read-only"
    read_only.mkdir()
    (read_only / ".clear-backup-target").touch()
    read_only.chmod(0o555)
    try:
        t, stop = _start(i, read_only)
        try:
            wait_for(lambda: _runs(i, "backup") == ["failed"])
            _wait_for_two_more_beats(i)
        finally:
            stop.set()
            t.join(10)
        assert not t.is_alive()
    finally:
        read_only.chmod(0o755)
    assert not any(p.name == "COMPLETE" for p in tmp_path.rglob("*"))
    ops = i.ops()
    try:
        row = last_run(ops, "backup", "backup")
        assert row is not None and "Permission" in row["detail"]
    finally:
        ops.close()

    gone = tmp_path / "gone"
    t, stop = _start(i, gone)
    try:
        wait_for(lambda: _runs(i, "backup") == ["failed", "failed"])
        _wait_for_two_more_beats(i)
    finally:
        stop.set()
        t.join(10)
    assert not t.is_alive()
    assert not gone.exists()
