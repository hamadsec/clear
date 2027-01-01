"""Acceptance tests drive the real app through FastAPI's test client, over a temporary /data."""

import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from datetime import time as dtime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from clear.api import routes
from clear.api.app import create_app
from clear.artifacts import ArtifactStore
from clear.auth import set_passphrase
from clear.config import Config
from clear.db import open_db
from clear.interpret.settings import load_settings, save_settings
from clear.items import ItemStore
from clear.migrate import migrate
from clear.stores import Store, artifact_root, db_path
from tests.acceptance.ask_bench import WorkerStub
from tests.unit.actions_helpers import NOW, TODAY, G
from tests.unit.interpret_helpers import MADE_UP_KEY, MADE_UP_KEY_2, seed_catalog
from tests.unit.test_interpret_apply import Db

PASSPHRASE = "made-up passphrase for tests"  # noqa: S105 - test material


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "config(**fields): Config fields for the app under test")


@pytest.fixture
def passphrase() -> str:
    return PASSPHRASE


@pytest.fixture
def data_root(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def cfg(request: pytest.FixtureRequest, data_root: Path) -> Config:
    marker = request.node.get_closest_marker("config")
    overrides: dict[str, Any] = dict(marker.kwargs) if marker else {}
    # No worker listens here: the askline port is a closed one on this machine, so a request to
    # it fails at once (Phase 4 Task 3). `worker_stub` starts a real one.
    return replace(Config(), data_root=data_root, **({"ask_url": "http://127.0.0.1:9"} | overrides))


def _client(cfg: Config) -> Iterator[TestClient]:
    # https, so the Secure cookie is sent back (R6).
    with TestClient(create_app(cfg), base_url="https://testserver") as c:
        yield c


@pytest.fixture
def fresh_anon(cfg: Config) -> Iterator[TestClient]:
    """No passphrase has been set yet."""
    yield from _client(cfg)


@pytest.fixture
def anon(cfg: Config) -> Iterator[TestClient]:
    """A passphrase is set; this client has not signed in."""
    conn = open_db(db_path(cfg, Store.OPS))
    try:
        migrate(conn, Store.OPS)
        set_passphrase(conn, PASSPHRASE)
    finally:
        conn.close()
    yield from _client(cfg)


@pytest.fixture
def client(anon: TestClient) -> TestClient:
    r = anon.post("/v1/session", json={"passphrase": PASSPHRASE})
    assert r.status_code == 204, r.text
    return anon


@pytest.fixture
def audit_rows(cfg: Config) -> Callable[[], list[dict[str, Any]]]:
    def rows() -> list[dict[str, Any]]:
        conn = open_db(db_path(cfg, Store.AUDIT), readonly=True)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM audit ORDER BY seq")]
        finally:
            conn.close()

    return rows


@pytest.fixture
def worker_stub(client: TestClient, tmp_path: Path) -> Iterator[WorkerStub]:
    """The worker's askline server, running on 127.0.0.1 with a made-up OpenRouter, a catalog,
    keys and a $10 cap; the api under test is pointed at it (Phase 4 Task 3)."""
    app_cfg: Config = client.app.state.cfg  # type: ignore[attr-defined]
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "openrouter_key").write_text(MADE_UP_KEY, encoding="ascii")
    (secrets / "openrouter_key_2").write_text(MADE_UP_KEY_2, encoding="ascii")
    ops = open_db(db_path(app_cfg, Store.OPS))
    try:
        seed_catalog(ops)
        save_settings(ops, replace(load_settings(ops), cap_usd=10.0))
    finally:
        ops.close()
    stub = WorkerStub(cfg=replace(app_cfg, timezone="UTC"), secrets=secrets)
    url = stub.start()
    client.app.state.cfg = replace(app_cfg, ask_url=url)  # type: ignore[attr-defined]
    try:
        yield stub
    finally:
        stub.stop()


@dataclass
class Seed:
    """Actions in the app's own stores, written as the worker writes them (derive/2, then the
    gate), and the api's clock set to a fixed local day (Phase 5 Task 4)."""

    g: G
    monkeypatch: pytest.MonkeyPatch

    def at(self, day: date, hour: int = 9) -> None:
        moment = datetime.combine(day, dtime(hour), tzinfo=UTC)
        self.monkeypatch.setattr(routes, "_now", lambda: moment)

    def cycle(self, day: date | None = None) -> None:
        now = NOW if day is None else datetime.combine(day, dtime(9), tzinfo=UTC)
        self.g.cycle(now=now)


@pytest.fixture
def seed(client: TestClient, cfg: Config, monkeypatch: pytest.MonkeyPatch) -> Iterator[Seed]:
    conn = open_db(db_path(cfg, Store.HOLDINGS))
    audit_conn = open_db(db_path(cfg, Store.AUDIT))
    ops = open_db(db_path(cfg, Store.OPS))
    store = ItemStore(conn, ArtifactStore(artifact_root(cfg, Store.HOLDINGS)), recover=False)
    s = Seed(G(Db(conn, audit_conn, store), ops), monkeypatch)
    s.at(TODAY)
    try:
        yield s
    finally:
        for c in (conn, audit_conn, ops):
            c.close()
