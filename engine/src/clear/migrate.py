"""Numbered SQL migrations, one set per kind of store."""

import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from clear.stores import Store

MIGRATIONS_ROOT = Path(__file__).parent / "migrations"

_SET = {
    Store.HOLDINGS: "base",
    Store.LOCKED: "base",
    Store.AUDIT: "audit",
    Store.OPS: "ops",
    Store.INDEX: "index",
}
FOREIGN_KEYS_OFF = "-- clear: foreign-keys-off"
_NAME = re.compile(r"^(\d{4})_.+\.sql$")


class SchemaTooNew(Exception):
    """The data was written by a newer Clear."""


class SchemaMismatch(Exception):
    """The store's schema is not the one this Clear expects."""


def _files(store: Store) -> list[tuple[int, str, Path]]:
    folder = MIGRATIONS_ROOT / _SET[store]
    if not folder.is_dir():
        return []
    found: list[tuple[int, str, Path]] = []
    for p in folder.iterdir():
        m = _NAME.match(p.name)
        if m:
            found.append((int(m.group(1)), p.stem, p))
    return sorted(found)


def _applied(conn: sqlite3.Connection) -> list[int]:
    has = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()
    if not has:
        return []
    return [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]


def _db_file(conn: sqlite3.Connection) -> Path:
    row = conn.execute("PRAGMA database_list").fetchone()
    return Path(row[2])


def _quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _apply_rebuilding(conn: sqlite3.Connection, body: str, record: str) -> None:
    """SQLite's twelve-step table change: foreign keys off around the transaction, and a
    foreign_key_check that must come back empty before COMMIT."""
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        try:
            conn.executescript("BEGIN IMMEDIATE;\n" + body + record)
            bad = conn.execute("PRAGMA foreign_key_check").fetchall()
            if bad:
                raise SchemaMismatch(
                    f"The migration left {len(bad)} row(s) that break a foreign key; "
                    "it was rolled back and nothing changed."
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def migrate(conn: sqlite3.Connection, store: Store) -> list[str]:
    files = _files(store)
    applied = _applied(conn)
    newest = files[-1][0] if files else 0
    if applied and applied[-1] > newest:
        raise SchemaTooNew(
            f"The {store.value} data is at version {applied[-1]}, which is newer than this "
            f"Clear understands (version {newest}). This Clear is older than the data: "
            "upgrade Clear."
        )
    pending = [f for f in files if f[0] not in set(applied)]
    if not pending:
        return []
    if applied:
        dest = sqlite3.connect(str(_db_file(conn)) + ".pre-migration")
        try:
            conn.backup(dest)
        finally:
            dest.close()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)"
    )
    done: list[str] = []
    for version, name, path in pending:
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = path.read_text(encoding="utf-8")
        record = (
            "\n;\nINSERT INTO schema_migrations (version, name, applied_at) "
            + f"VALUES ({version}, {_quote(name)}, {_quote(stamp)});\n"
        )
        if body.split("\n", 1)[0].rstrip("\r") == FOREIGN_KEYS_OFF:
            _apply_rebuilding(conn, body, record)
        else:
            # executescript would COMMIT an open transaction, so the BEGIN lives inside the
            # script: the file and its schema_migrations row are one transaction, rolled back
            # on any error.
            try:
                conn.executescript("BEGIN IMMEDIATE;\n" + body + record + "COMMIT;")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        done.append(name)
    return done


def require_schema(conn: sqlite3.Connection, store: Store) -> None:
    files = _files(store)
    expected = files[-1][0] if files else 0
    applied = _applied(conn)
    have = applied[-1] if applied else 0
    if have != expected:
        raise SchemaMismatch(
            f"The {store.value} store is at schema version {have} but this Clear expects "
            f"version {expected}. The api service migrates stores when it starts; "
            "start it first."
        )
