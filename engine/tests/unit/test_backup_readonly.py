"""The backup service never writes the stores it copies, checked while it runs.

The backup mounts holdings, locked and audit read-write, because SQLite cannot open a WAL
database through a read-only mount (Task 12, Architecture 6.2). So its read-only promise rests
here: every database and artifact folder the backup service's code opens under those three
stores is watched at run time, through `backup-now`, the restore drill and one pass of the
service loop. Restore (clear/backup/restore.py `restore`) writes the data root by design and is
a separate, hand-run service; it is not covered here.
"""

import ast
import hashlib
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

import clear.backup
from clear.artifacts import ArtifactStore
from clear.backup.drill import restore_drill
from clear.backup.run import backup_once
from clear.backup.schedule import run_backup_service
from clear.config import WEEKDAYS
from tests.unit.backup_helpers import Installation

GUARDED = ("holdings", "locked", "audit")


@dataclass
class Watch:
    data_root: Path
    databases: list[tuple[Path, bool]] = field(default_factory=list)  # (path, read-only?)
    artifact_stores: list[tuple[Path, bool]] = field(default_factory=list)

    def guarded(self, path: Path) -> bool:
        p = path.resolve()
        return any(p.is_relative_to((self.data_root / s).resolve()) for s in GUARDED)

    def violations(self) -> list[str]:
        bad = [f"database {p} opened writable" for p, ro in self.databases if not ro]
        bad += [f"artifact folder {p} opened writable" for p, ro in self.artifact_stores if not ro]
        return bad


def _database(target: Any, uri: bool) -> tuple[Path, bool]:
    """Which file a sqlite3.connect call opens, and whether it is read-only."""
    text = str(target)
    if uri and text.startswith("file:"):
        parts = urlsplit(text)
        mode = parse_qs(parts.query).get("mode", [""])[0]
        immutable = parse_qs(parts.query).get("immutable", [""])[0] == "1"
        return Path(parts.path), mode == "ro" or immutable
    return Path(text), False


@pytest.fixture
def watch(installation: Installation, monkeypatch: pytest.MonkeyPatch) -> Iterator[Watch]:
    w = Watch(installation.cfg.data_root)
    real_connect = sqlite3.connect
    real_init = ArtifactStore.__init__

    def connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        path, ro = _database(database, bool(kwargs.get("uri")))
        if w.guarded(path):
            w.databases.append((path, ro))
        conn: sqlite3.Connection = real_connect(database, *args, **kwargs)
        return conn

    def init(self: ArtifactStore, root: Path, *, readonly: bool = False) -> None:
        if w.guarded(root):
            w.artifact_stores.append((root, readonly))
        real_init(self, root, readonly=readonly)

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(ArtifactStore, "__init__", init)
    yield w


def _fingerprint(data_root: Path) -> dict[str, tuple[str, int]]:
    """sha256 and mtime of every file in the guarded stores (SQLite's -wal/-shm aside)."""
    out: dict[str, tuple[str, int]] = {}
    for store in GUARDED:
        for f in sorted((data_root / store).rglob("*")):
            if f.is_file() and not f.name.endswith(("-wal", "-shm")):
                out[str(f.relative_to(data_root))] = (
                    hashlib.sha256(f.read_bytes()).hexdigest(),
                    f.stat().st_mtime_ns,
                )
    return out


def _wait_for(pred: Callable[[], bool], timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def _results(inst: Installation, kind: str) -> list[str]:
    ops = inst.ops()
    try:
        return [
            r["result"]
            for r in ops.execute(
                "SELECT result FROM run WHERE service = 'backup' AND kind = ?", (kind,)
            )
        ]
    finally:
        ops.close()


def test_backup_code_never_opens_a_writable_connection(
    installation: Installation, target: Path, watch: Watch
) -> None:
    i = installation
    i.cfg = replace(i.cfg, drill_weekday=WEEKDAYS[datetime.now(UTC).weekday()])
    before = _fingerprint(i.cfg.data_root)
    assert any(k.endswith("holdings.db") for k in before)

    # `backup`: the service. On a fresh install it backs up at once, and drills today.
    stop = threading.Event()
    t = threading.Thread(
        target=run_backup_service,
        args=(i.cfg, target, i.ident, i.scratch),
        kwargs={"stop": stop},
    )
    t.start()
    try:
        _wait_for(
            lambda: _results(i, "backup") == ["ok"] and _results(i, "restore_drill") == ["ok"]
        )
    finally:
        stop.set()
        t.join(10)
    assert not t.is_alive()
    backup_once(i.cfg, target, i.ident, i.scratch)  # `backup-now`
    restore_drill(i.cfg, target, i.ident, i.scratch)  # `restore-drill`
    assert _results(i, "backup") == ["ok", "ok"]
    assert _results(i, "restore_drill") == ["ok", "ok"]

    assert watch.violations() == []
    # Not vacuous: the backup really read all three stores and both artifact folders.
    opened = {p.name for p, _ in watch.databases}
    assert {"holdings.db", "locked.db", "audit.db"} <= opened
    assert {p.name for p, _ in watch.artifact_stores} == {"artifacts", "artifacts-locked"}
    assert _fingerprint(i.cfg.data_root) == before


def test_the_guard_catches_a_writable_open(installation: Installation, watch: Watch) -> None:
    """The watch itself works: a writable open and a writable store under the data root."""
    from clear.db import open_db
    from clear.stores import Store, artifact_root, db_path

    open_db(db_path(installation.cfg, Store.HOLDINGS)).close()
    ArtifactStore(artifact_root(installation.cfg, Store.LOCKED))
    open_db(db_path(installation.cfg, Store.AUDIT), readonly=True).close()
    assert len(watch.violations()) == 2


def test_backup_modules_take_no_aliased_imports() -> None:
    """A second, static line: no renamed import could hide an open from a reader of the code."""
    watched = {"open_db", "connect", "ArtifactStore", "sqlite3"}
    for module in sorted(Path(clear.backup.__file__).parent.glob("*.py")):
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom | ast.Import):
                for alias in node.names:
                    assert not (alias.name in watched and alias.asname), (
                        f"{module.name}:{node.lineno} imports {alias.name} as {alias.asname}"
                    )
