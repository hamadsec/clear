"""Idle loops for the worker and the Gmail connector (Phase 1).

They prove they are alive with a heartbeat each cycle and do no other work. The worker names
the stores it uses one by one; it never iterates over all stores.
"""

import sqlite3
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from clear import __version__
from clear.config import Config
from clear.db import check_filesystem, open_db
from clear.migrate import SchemaMismatch, migrate, require_schema
from clear.runs import beat, record_run
from clear.stores import Store, db_path


@contextmanager
def _open_migrated(cfg: Config, store: Store) -> Iterator[sqlite3.Connection]:
    """Open a store the api has already set up, read-only, and check its schema."""
    path: Path = db_path(cfg, store)
    if not path.exists():
        raise SchemaMismatch(
            f"The {store.value} store does not exist yet: the api has not set it up. "
            "Start the api first."
        )
    conn = open_db(path, readonly=True)
    try:
        require_schema(conn, store)
        yield conn
    finally:
        conn.close()


def open_ops(cfg: Config) -> sqlite3.Connection:
    """The ops store, read-write, once the api has set it up (SchemaMismatch otherwise)."""
    with _open_migrated(cfg, Store.OPS):
        pass
    return open_db(db_path(cfg, Store.OPS))


def _beat_safely(ops: sqlite3.Connection, cfg: Config, service: str) -> None:
    """A failed heartbeat is reported in one line and retried next cycle; it never ends the loop."""
    try:
        beat(ops, service, cfg.cycle_seconds, __version__)
    except Exception as e:
        print(
            f"The {service} heartbeat could not be recorded ({type(e).__name__}); "
            "trying again next cycle.",
            file=sys.stderr,
        )


def _beat_until_stopped(
    ops: sqlite3.Connection, cfg: Config, service: str, stop: threading.Event
) -> None:
    _beat_safely(ops, cfg, service)
    while not stop.wait(cfg.cycle_seconds):
        _beat_safely(ops, cfg, service)


def run_worker(cfg: Config, *, stop: threading.Event) -> None:
    for store in (Store.HOLDINGS, Store.INDEX, Store.AUDIT, Store.OPS):
        check_filesystem(db_path(cfg, store).parent)
    for store in (Store.HOLDINGS, Store.AUDIT):
        with _open_migrated(cfg, store):
            pass
    ops = open_ops(cfg)
    try:
        index = open_db(db_path(cfg, Store.INDEX))
        try:
            migrate(index, Store.INDEX)
        finally:
            index.close()
        _beat_until_stopped(ops, cfg, "worker", stop)
    finally:
        ops.close()


def run_connector(cfg: Config, *, stop: threading.Event) -> None:
    ops = open_ops(cfg)
    try:
        with record_run(ops, "connector-gmail", "fetch") as run:
            run.result("skipped", reason="not configured")
        _beat_until_stopped(ops, cfg, "connector-gmail", stop)
    finally:
        ops.close()
