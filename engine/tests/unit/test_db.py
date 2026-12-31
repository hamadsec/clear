import multiprocessing
import sqlite3
import time
from multiprocessing.synchronize import Event
from pathlib import Path
from typing import Any

import pytest

import clear.db
from clear.db import StoreBusy, UnsafeFilesystem, check_filesystem, is_busy, open_db, write_tx


def test_open_db_sets_every_pragma(tmp_path: Path) -> None:
    c = open_db(tmp_path / "t.db")
    got = [
        c.execute(f"pragma {p}").fetchone()[0]
        for p in ("journal_mode", "synchronous", "busy_timeout", "foreign_keys")
    ]
    assert got == ["wal", 2, 5000, 1]


def test_open_db_creates_parent_dirs(tmp_path: Path) -> None:
    open_db(tmp_path / "a" / "b" / "t.db").close()
    assert (tmp_path / "a" / "b" / "t.db").exists()


def test_readonly_refuses_writes_and_keeps_pragmas(tmp_path: Path) -> None:
    open_db(tmp_path / "t.db").execute("create table x (a)")
    r = open_db(tmp_path / "t.db", readonly=True)
    assert r.execute("pragma busy_timeout").fetchone()[0] == 5000
    assert r.execute("pragma foreign_keys").fetchone()[0] == 1
    with pytest.raises(sqlite3.OperationalError):
        r.execute("insert into x values (1)")


def test_readonly_does_not_create(tmp_path: Path) -> None:
    with pytest.raises(sqlite3.OperationalError):
        open_db(tmp_path / "nope" / "t.db", readonly=True)
    assert not (tmp_path / "nope").exists()


def test_secure_delete_on_for_base_stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Retracted content must not linger in free pages of holdings, locked or index (review I3).
    # Some SQLite builds already default to on; start from off so the test sees open_db act.
    real = sqlite3.connect

    def connect_off(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        c: sqlite3.Connection = real(*args, **kwargs)
        c.execute("PRAGMA secure_delete = OFF")
        return c

    monkeypatch.setattr(sqlite3, "connect", connect_off)
    for name in ("holdings", "locked", "index"):
        c = open_db(tmp_path / name / f"{name}.db")
        assert c.execute("pragma secure_delete").fetchone()[0] == 1, name
        c.close()
        r = open_db(tmp_path / name / f"{name}.db", readonly=True)
        assert r.execute("pragma secure_delete").fetchone()[0] == 0, name  # untouched
        r.close()
    for name in ("ops", "audit"):
        c = open_db(tmp_path / name / f"{name}.db")
        assert c.execute("pragma secure_delete").fetchone()[0] == 0, name
        c.close()


def test_rows_are_named(tmp_path: Path) -> None:
    c = open_db(tmp_path / "t.db")
    assert c.execute("select 1 as one").fetchone()["one"] == 1


def test_write_tx_commits(tmp_path: Path) -> None:
    c = open_db(tmp_path / "t.db")
    c.execute("create table x (a)")
    with write_tx(c):
        c.execute("insert into x values (1)")
    assert not c.in_transaction
    assert c.execute("select count(*) from x").fetchone()[0] == 1


def test_write_tx_rolls_back_on_error(tmp_path: Path) -> None:
    c = open_db(tmp_path / "t.db")
    c.execute("create table x (a)")
    with pytest.raises(RuntimeError), write_tx(c):
        c.execute("insert into x values (1)")
        raise RuntimeError("boom")
    assert c.execute("select count(*) from x").fetchone()[0] == 0
    assert not c.in_transaction


MOUNTS = (
    "overlay / overlay rw 0 0\n"
    "/dev/sda1 /data ext4 rw 0 0\n"
    "C:\\134 /data/holdings 9p rw 0 0\n"
    "share /mnt/my\\040share cifs rw 0 0\n"
    "x /mnt/fuse fuse.sshfs rw 0 0\n"
)


def fake(tmp_path: Path) -> Path:
    p = tmp_path / "mounts"
    p.write_text(MOUNTS)
    return p


def test_check_filesystem_refuses_shared_folder(tmp_path: Path) -> None:
    with pytest.raises(UnsafeFilesystem, match="named volume") as e:
        check_filesystem(Path("/data/holdings/holdings.db"), mounts_file=fake(tmp_path))
    assert "9p" in str(e.value)
    assert "/data/holdings" in str(e.value)


def test_check_filesystem_uses_longest_prefix(tmp_path: Path) -> None:
    check_filesystem(Path("/data/ops/ops.db"), mounts_file=fake(tmp_path))
    check_filesystem(Path("/data"), mounts_file=fake(tmp_path))


def test_check_filesystem_decodes_escapes_and_fuse(tmp_path: Path) -> None:
    with pytest.raises(UnsafeFilesystem, match="cifs"):
        check_filesystem(Path("/mnt/my share/x"), mounts_file=fake(tmp_path))
    with pytest.raises(UnsafeFilesystem, match="fuse.sshfs"):
        check_filesystem(Path("/mnt/fuse/x"), mounts_file=fake(tmp_path))


def test_check_filesystem_prefix_is_whole_components(tmp_path: Path) -> None:
    check_filesystem(Path("/data/holdings2/x"), mounts_file=fake(tmp_path))


def test_a_failed_commit_leaves_no_transaction_open(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "x.db")
    conn.execute("CREATE TABLE p (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE c (p_id INTEGER REFERENCES p(id) DEFERRABLE INITIALLY DEFERRED)")
    with pytest.raises(sqlite3.IntegrityError):
        with write_tx(conn):
            conn.execute("INSERT INTO c VALUES (99)")
    assert not conn.in_transaction
    with write_tx(conn):
        conn.execute("INSERT INTO p VALUES (1)")
    assert conn.execute("SELECT count(*) FROM p").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM c").fetchone()[0] == 0


def _write_back_to_back(path: str, started: Event, seconds: float) -> None:
    conn = open_db(Path(path))
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        with write_tx(conn):
            conn.execute("INSERT INTO x VALUES (1)")
        started.set()


def test_write_lock_is_not_starved(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    conn = open_db(path)
    conn.execute("CREATE TABLE x (a)")
    ctx = multiprocessing.get_context("spawn")
    started = ctx.Event()
    proc = ctx.Process(target=_write_back_to_back, args=(str(path), started, 8.0))
    proc.start()
    try:
        assert started.wait(30)
        time.sleep(0.5)
        t0 = time.monotonic()
        with write_tx(conn):
            conn.execute("INSERT INTO x VALUES (2)")
        elapsed = time.monotonic() - t0
    finally:
        proc.join(30)
        if proc.is_alive():
            proc.terminate()
            proc.join()
            pytest.fail("the background writer did not finish")
    assert proc.exitcode == 0
    assert elapsed < 2.0


def test_store_busy_after_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "t.db"
    first = open_db(path)
    first.execute("CREATE TABLE x (a)")
    second = open_db(path)
    second.execute("BEGIN IMMEDIATE")
    monkeypatch.setattr(clear.db, "WRITE_LOCK_DEADLINE_S", 0.2)
    with pytest.raises(StoreBusy, match="nothing was saved") as e, write_tx(first):
        pass
    assert isinstance(e.value, sqlite3.OperationalError)
    assert first.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    second.execute("ROLLBACK")


@pytest.mark.parametrize(
    ("code", "retry"),
    [(5, True), (6, True), (261, True), (517, True), (1, False), (11, False), (None, False)],
)
def test_is_busy_includes_extended_codes(code: int | None, retry: bool) -> None:
    e = sqlite3.OperationalError("x")
    e.sqlite_errorcode = code  # type: ignore[assignment]
    assert is_busy(e) is retry
