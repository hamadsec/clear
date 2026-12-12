import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from clear.db import open_db
from clear.migrate import migrate
from clear.runs import SERVICES, ServiceStatus, beat, last_run, record_run, runs_on_day, status
from clear.stores import Store


@pytest.fixture
def conn(tmp_path: Path):  # type: ignore[no-untyped-def]
    c = open_db(tmp_path / "ops.db")
    migrate(c, Store.OPS)
    return c


def beat_at(conn, service: str, interval: int, at: datetime) -> None:  # type: ignore[no-untyped-def]
    beat(conn, service, interval, "0.0.0", at=at)


def state(statuses: list[ServiceStatus], service: str) -> str:
    return next(s.state for s in statuses if s.service == service)


def test_fr_21_4_failure_is_recorded_not_swallowed(conn) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(OSError):
        with record_run(conn, "backup", "backup"):
            raise OSError("No space left on device")
    r = last_run(conn, "backup", "backup")
    assert r is not None
    assert r["result"] == "failed" and "No space left" in r["detail"] and r["finished_at"]


def test_fr_21_4_nothing_is_distinct_from_ok(conn) -> None:  # type: ignore[no-untyped-def]
    with record_run(conn, "worker", "extract") as h:
        h.result("nothing", count=0)
    r = last_run(conn, "worker", "extract")
    assert r is not None and r["result"] == "nothing"
    assert json.loads(r["detail"]) == {"count": 0}
    assert last_run(conn, "worker", "extract", "ok") is None
    assert last_run(conn, "worker", "extract", "nothing") is not None


def test_leaving_without_a_result_is_failed(conn) -> None:  # type: ignore[no-untyped-def]
    with record_run(conn, "worker", "extract"):
        pass
    r = last_run(conn, "worker", "extract")
    assert r is not None and r["result"] == "failed"
    assert json.loads(r["detail"]) == {"error": "no result recorded"}


def test_a_run_in_progress_is_visible_with_no_result(conn) -> None:  # type: ignore[no-untyped-def]
    with record_run(conn, "backup", "backup") as h:
        r = last_run(conn, "backup", "backup")
        assert r is not None and r["id"] == h.id
        assert r["result"] is None and r["finished_at"] is None
        assert not conn.in_transaction
        h.result("ok")
    r = last_run(conn, "backup", "backup")
    assert r is not None and r["result"] == "ok" and r["finished_at"]


def test_exception_merges_with_detail_already_given(conn) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError):
        with record_run(conn, "worker", "extract") as h:
            h.result("ok", count=3)
            raise ValueError("boom")
    r = last_run(conn, "worker", "extract")
    assert r is not None and r["result"] == "failed"
    assert json.loads(r["detail"]) == {"count": 3, "error": "ValueError: boom"}


def test_fr_21_5_status_is_computed_from_the_beat(conn) -> None:  # type: ignore[no-untyped-def]
    t0 = datetime(2027, 1, 1, tzinfo=UTC)
    beat_at(conn, "worker", 60, t0)
    assert state(status(conn, t0 + timedelta(seconds=180)), "worker") == "running"
    assert state(status(conn, t0 + timedelta(seconds=181)), "worker") == "stopped"
    assert state(status(conn, t0), "backup") == "never started"


def test_status_lists_all_four_in_order_and_beat_upserts(conn) -> None:  # type: ignore[no-untyped-def]
    t0 = datetime(2027, 1, 1, tzinfo=UTC)
    beat(conn, "api", 30, "1", at=t0)
    beat(conn, "api", 30, "2", at=t0 + timedelta(seconds=5))
    result = status(conn, t0 + timedelta(seconds=6))
    assert (
        [s.service for s in result]
        == list(SERVICES)
        == ["api", "worker", "connector-gmail", "backup"]
    )
    assert result[0].version == "2" and result[0].last_beat == "2027-01-01T00:00:05.000000Z"
    assert result[1].last_beat is None and result[1].version is None


def test_runs_on_day_uses_the_local_day(conn) -> None:  # type: ignore[no-untyped-def]
    conn.execute(
        "INSERT INTO run (id, service, kind, started_at) VALUES "
        "('a','api','x','2027-01-01T22:30:00.000000Z'),"
        "('b','api','x','2027-01-02T21:30:00.000000Z'),"
        "('c','api','x','2027-01-02T22:30:00.000000Z')"
    )
    rows = runs_on_day(conn, date(2027, 1, 2), "Europe/Helsinki")
    assert [r["id"] for r in rows] == ["a", "b"]


def test_a_failed_closing_update_never_masks_the_body_error(conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import clear.runs as runs

    def broken(*_a: object, **_k: object) -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(runs, "_stamp", lambda _m: "2027-01-01T00:00:00.000000Z")
    with pytest.raises(OSError, match="No space left"):
        with record_run(conn, "backup", "backup"):
            monkeypatch.setattr(runs, "write_tx", broken)
            raise OSError("No space left on device")


def test_a_failed_closing_update_is_raised_when_the_body_succeeded(conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import clear.runs as runs

    def broken(*_a: object, **_k: object) -> None:
        raise sqlite3.OperationalError("disk full")

    with pytest.raises(sqlite3.OperationalError):
        with record_run(conn, "backup", "backup") as h:
            h.result("ok")
            monkeypatch.setattr(runs, "write_tx", broken)


def test_a_lone_surrogate_in_an_error_message_is_recorded(conn) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(OSError):
        with record_run(conn, "worker", "extract"):
            raise OSError("bad name \udcff")
    r = last_run(conn, "worker", "extract")
    assert r is not None and r["result"] == "failed" and r["finished_at"]
    assert "\udcff" in json.loads(r["detail"])["error"]


def test_a_non_serialisable_detail_is_recorded(conn) -> None:  # type: ignore[no-untyped-def]
    with record_run(conn, "worker", "extract") as h:
        h.result("ok", when=date(2027, 1, 1), thing=object())
    r = last_run(conn, "worker", "extract")
    assert r is not None and r["result"] == "ok" and r["finished_at"]


def test_a_closing_type_error_never_masks_the_body_error(conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import clear.runs as runs

    def broken(*_a: object, **_k: object) -> None:
        raise TypeError("cannot serialise")

    with pytest.raises(OSError, match="No space left"):
        with record_run(conn, "backup", "backup"):
            monkeypatch.setattr(runs, "_json", broken)
            raise OSError("No space left on device")
