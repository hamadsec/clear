"""Opening SQLite safely."""

import random
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

BUSY_TIMEOUT_MS = 5000
WRITE_LOCK_DEADLINE_S = 30.0
_SQLITE_BUSY = 5
_SQLITE_LOCKED = 6

# Stores whose freed pages are overwritten with zeros, so retracted content does not linger.
# The index holds tokens of retracted items until a merge frees their pages (review I3).
_SECURE_DELETE_DIRS = {"holdings", "locked", "index"}

_REFUSED_TYPES = {"9p", "drvfs", "virtiofs", "cifs", "smb3", "nfs", "nfs4", "vboxsf"}


class UnsafeFilesystem(Exception):
    """The database folder is on a filesystem SQLite cannot lock reliably."""


def open_db(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, isolation_level=None)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        if not readonly:
            raise
    conn.execute("PRAGMA synchronous = FULL")
    if not readonly and path.parent.name in _SECURE_DELETE_DIRS:
        conn.execute("PRAGMA secure_delete = ON")
    return conn


class StoreBusy(sqlite3.OperationalError):
    """The write lock could not be taken before the deadline; nothing was written."""


def is_busy(e: sqlite3.OperationalError) -> bool:
    """True for SQLITE_BUSY / SQLITE_LOCKED, including extended codes (261, 517, ...)."""
    code = e.sqlite_errorcode
    return code is not None and (code & 0xFF) in (_SQLITE_BUSY, _SQLITE_LOCKED)


def _begin_immediate(conn: sqlite3.Connection) -> None:
    """Take the write lock by polling briefly, so writers take turns.

    SQLite's own busy handler sleeps up to 100 ms between tries and almost never lands in
    the gap between one writer's COMMIT and its next BEGIN, so a waiter can starve.
    """
    deadline = time.monotonic() + WRITE_LOCK_DEADLINE_S
    conn.execute("PRAGMA busy_timeout = 0")
    try:
        while True:
            try:
                conn.execute("BEGIN IMMEDIATE")
                return
            except sqlite3.OperationalError as e:
                if not is_busy(e):
                    raise
                if time.monotonic() >= deadline:
                    raise StoreBusy("the store is busy; nothing was saved, try again") from e
            time.sleep(random.uniform(0.0005, 0.002))  # noqa: S311 - retry jitter, not security
    finally:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[None]:
    _begin_immediate(conn)
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    try:
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _unescape(field: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(field):
        if field[i] == "\\" and i + 4 <= len(field) and field[i + 1 : i + 4].isdigit():
            out.append(chr(int(field[i + 1 : i + 4], 8)))
            i += 4
        else:
            out.append(field[i])
            i += 1
    return "".join(out)


def check_filesystem(path: Path, *, mounts_file: Path = Path("/proc/mounts")) -> None:
    target = path.as_posix().rstrip("/") or "/"
    best: tuple[str, str] | None = None
    for line in mounts_file.read_text().splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        point = _unescape(fields[1]).rstrip("/") or "/"
        if point != "/" and target != point and not target.startswith(point + "/"):
            continue
        if best is None or len(point) >= len(best[0]):
            best = (point, fields[2])
    if best is None:
        return
    point, fstype = best
    if fstype in _REFUSED_TYPES or fstype.startswith("fuse"):
        raise UnsafeFilesystem(
            f"{path} is on a {fstype} filesystem (mounted at {point}). "
            "Clear's databases must be in a Docker named volume."
        )


def mount_options(path: Path, *, mounts_file: Path = Path("/proc/mounts")) -> list[str] | None:
    """The options of the mount whose mount point is exactly `path`, or None if none is.

    When several mounts share the point, the last one listed is the one on top.
    """
    target = path.as_posix().rstrip("/") or "/"
    options: list[str] | None = None
    for line in mounts_file.read_text().splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        if (_unescape(fields[1]).rstrip("/") or "/") == target:
            options = fields[3].split(",")
    return options
