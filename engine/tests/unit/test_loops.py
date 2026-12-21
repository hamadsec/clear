import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from clear import loops
from clear.config import Config
from clear.db import open_db
from clear.interpret.settings import load_settings, save_settings
from clear.loops import run_connector, run_worker
from clear.migrate import SchemaMismatch, migrate
from clear.runs import beat, last_run, status
from clear.stores import Store, db_path


@pytest.fixture
def empty_cfg(tmp_path: Path) -> Config:
    return Config(data_root=tmp_path, cycle_seconds=1)


@pytest.fixture
def cfg(empty_cfg: Config) -> Config:
    for store in (Store.HOLDINGS, Store.AUDIT, Store.OPS):
        conn = open_db(db_path(empty_cfg, store))
        migrate(conn, store)
        conn.close()
    return empty_cfg


def wait_for(pred: Callable[[], bool], timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError("condition not met in time")


def _state(cfg: Config, service: str) -> str:
    conn = open_db(db_path(cfg, Store.OPS), readonly=True)
    try:
        return next(s.state for s in status(conn, datetime.now(UTC)) if s.service == service)
    finally:
        conn.close()


def test_worker_beats_and_stops(cfg: Config) -> None:
    stop = threading.Event()
    t = threading.Thread(target=run_worker, args=(cfg,), kwargs={"stop": stop})
    t.start()
    try:
        wait_for(lambda: _state(cfg, "worker") == "running")
    finally:
        stop.set()
        t.join(5)
    assert not t.is_alive()


def test_worker_refuses_a_store_the_api_has_not_migrated(empty_cfg: Config) -> None:
    with pytest.raises(SchemaMismatch):
        run_worker(empty_cfg, stop=threading.Event())


def test_con_2_1_worker_code_cannot_name_the_locked_store() -> None:
    src = Path(loops.__file__).read_text()
    assert "LOCKED" not in src and "locked" not in src


def test_connector_says_not_configured(cfg: Config) -> None:
    stop = threading.Event()
    t = threading.Thread(target=run_connector, args=(cfg,), kwargs={"stop": stop})
    t.start()
    try:
        wait_for(lambda: _state(cfg, "connector-gmail") == "running")
    finally:
        stop.set()
        t.join(5)
    assert not t.is_alive()
    conn = open_db(db_path(cfg, Store.OPS), readonly=True)
    try:
        row = last_run(conn, "connector-gmail", "fetch")
        assert row is not None and row["result"] == "skipped"
        assert "not configured" in row["detail"]
    finally:
        conn.close()


def test_connector_refuses_an_unmigrated_ops_store(empty_cfg: Config) -> None:
    with pytest.raises(SchemaMismatch):
        run_connector(empty_cfg, stop=threading.Event())


def test_worker_creates_the_index_store(cfg: Config) -> None:
    stop = threading.Event()
    t = threading.Thread(target=run_worker, args=(cfg,), kwargs={"stop": stop})
    t.start()
    try:
        wait_for(lambda: db_path(cfg, Store.INDEX).exists())
        wait_for(lambda: _state(cfg, "worker") == "running")
    finally:
        stop.set()
        t.join(5)
    assert not t.is_alive()


@pytest.mark.parametrize(
    "runner,service", [(run_worker, "worker"), (run_connector, "connector-gmail")]
)
def test_a_failed_heartbeat_does_not_stop_the_loop(
    cfg: Config, monkeypatch: pytest.MonkeyPatch, runner: Callable[..., None], service: str
) -> None:
    real = beat
    calls: list[int] = []

    def flaky(*args: object, **kwargs: object) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("clear.loops.beat", flaky)
    stop = threading.Event()
    t = threading.Thread(target=runner, args=(cfg,), kwargs={"stop": stop})
    t.start()
    try:
        wait_for(lambda: _state(cfg, service) == "running")
    finally:
        stop.set()
        t.join(5)
    assert not t.is_alive() and len(calls) >= 2


def _ops(cfg: Config) -> sqlite3.Connection:
    return open_db(db_path(cfg, Store.OPS))


def _run_briefly(cfg: Config, until: Callable[[], bool], **kwargs: object) -> None:
    stop = threading.Event()
    t = threading.Thread(target=run_worker, args=(cfg,), kwargs={"stop": stop, **kwargs})
    t.start()
    try:
        wait_for(until)
    finally:
        stop.set()
        t.join(10)
    assert not t.is_alive()


def test_carry_3_a_damaged_start_moment_does_not_crash_the_worker(cfg: Config) -> None:
    ops = _ops(cfg)
    ops.execute("UPDATE setting SET value = 'not json' WHERE key = 'interpret.from'")

    def paused() -> bool:
        row = last_run(ops, "worker", "interpret")
        return row is not None and _state(cfg, "worker") == "running"

    try:
        _run_briefly(cfg, paused, secrets=Path(cfg.data_root) / "no-secrets")
        row = last_run(ops, "worker", "interpret")
        assert row is not None and row["result"] == "skipped"
        assert json.loads(row["detail"])["status"].startswith("paused:")
    finally:
        ops.close()


def test_the_worker_interprets_a_new_note(cfg: Config, tmp_path: Path) -> None:
    from clear.artifacts import ArtifactStore
    from clear.items import Item, ItemStore
    from clear.stores import artifact_root
    from tests.unit.interpret_helpers import MADE_UP_KEY, Recorder
    from tests.unit.test_interpret_loop import NOTE, Fake, seed_catalog

    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "openrouter_key").write_text(MADE_UP_KEY, encoding="ascii")
    (secrets / "openrouter_key_2").write_text("", encoding="ascii")
    ops = _ops(cfg)
    seed_catalog(ops)
    ops.execute(  # a fixed start moment: the test does not depend on two clocks agreeing
        "UPDATE setting SET value = ? WHERE key = 'interpret.from'",
        (json.dumps("2026-01-01T00:00:00.000000Z"),),
    )
    save_settings(ops, replace(load_settings(ops), cap_usd=5.0))
    holdings = open_db(db_path(cfg, Store.HOLDINGS))
    when = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    item = str(uuid.uuid7())
    ItemStore(holdings, ArtifactStore(artifact_root(cfg, Store.HOLDINGS))).insert(
        Item(
            item,
            "text",
            "own",
            "captured by the owner",
            False,
            "capture",
            "owner",
            when,
            when,
            NOTE,
            None,
            "text/plain; charset=utf-8",
            len(NOTE.encode()),
            None,
        )
    )

    def done() -> bool:
        row = holdings.execute(
            "SELECT status FROM interpret_state WHERE item_id = ?", (item,)
        ).fetchone()
        return row is not None and row[0] == "done"

    try:
        _run_briefly(cfg, done, transport=Recorder(Fake()).transport(), secrets=secrets)
        facts = holdings.execute("SELECT count(*) FROM fact WHERE item_id = ?", (item,))
        assert facts.fetchone()[0] == 5
        run = last_run(ops, "worker", "interpret", "ok")
        assert run is not None and json.loads(run["detail"])["proposals_applied"] == 1
    finally:
        holdings.close()
        ops.close()
