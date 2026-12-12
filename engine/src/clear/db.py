"""Opening SQLite safely."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

BUSY_TIMEOUT_MS = 5000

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
    return conn


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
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
