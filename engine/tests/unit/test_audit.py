import multiprocessing
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from clear.audit import AuditLog
from clear.db import open_db
from clear.migrate import migrate
from clear.stores import Store


def make_log(path: Path, service: str = "api") -> AuditLog:
    conn = open_db(path)
    migrate(conn, Store.AUDIT)
    return AuditLog(conn, service)


@pytest.fixture
def log(tmp_path: Path) -> AuditLog:
    return make_log(tmp_path / "audit.db")


def test_chain_holds_after_appends(log: AuditLog) -> None:
    for i in range(50):
        log.append(actor="owner", purpose="capture", op="capture.create", item_id=str(i))
    assert log.verify() is None


def test_empty_log_verifies(log: AuditLog) -> None:
    assert log.verify() is None


def test_nfr_7_3_update_and_delete_are_blocked(log: AuditLog) -> None:
    log.append(actor="owner", purpose="view", op="item.read")
    for sql in ("update audit set actor = 'x'", "delete from audit"):
        with pytest.raises(sqlite3.IntegrityError):
            log.conn.execute(sql)


def test_tampering_is_detected(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    log = make_log(path)
    for i in range(5):
        log.append(actor="owner", purpose="view", op="item.read", item_id=str(i))
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("DROP TRIGGER audit_no_update")
    raw.execute("UPDATE audit SET actor = 'mallory' WHERE seq = 3")
    raw.close()
    assert log.verify() == 3
    ro = open_db(path, readonly=True)
    assert AuditLog(ro, "api").verify() == 3


def _append_many(path: str, service: str) -> None:
    log = make_log(Path(path), service)
    for i in range(500):
        log.append(actor="owner", purpose="view", op="item.read", item_id=str(i))


def test_two_services_appending_at_once_keep_one_chain(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    make_log(path).conn.close()
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_append_many, args=(str(path), s)) for s in ("api", "worker")]
    for p in procs:
        p.start()
    for p in procs:
        p.join()
        assert p.exitcode == 0
    log = make_log(path)
    seqs = [r["seq"] for r in log.conn.execute("SELECT seq FROM audit ORDER BY seq")]
    assert seqs == list(range(1, 1001))
    assert log.verify() is None


def test_on_day_uses_the_configured_timezone(log: AuditLog) -> None:
    log.append(
        actor="owner",
        purpose="view",
        op="item.read",
        at=datetime(2027, 1, 1, 23, 30, tzinfo=UTC),
    )
    log.append(
        actor="owner",
        purpose="view",
        op="item.read",
        at=datetime(2027, 1, 1, 12, 0, tzinfo=UTC),
    )
    assert [r["seq"] for r in log.on_day(date(2027, 1, 1), "UTC")] == [1, 2]
    assert [r["seq"] for r in log.on_day(date(2027, 1, 1), "Europe/Helsinki")] == [2]
    assert [r["seq"] for r in log.on_day(date(2027, 1, 2), "Europe/Helsinki")] == [1]
    assert log.on_day(date(2027, 1, 2), "UTC") == []
