import sqlite3
from pathlib import Path

import pytest

from clear.db import UnsafeFilesystem, check_filesystem, open_db, write_tx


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
