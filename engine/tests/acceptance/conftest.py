"""Acceptance tests drive the real app through FastAPI's test client, over a temporary /data."""

import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from clear.api.app import create_app
from clear.auth import set_passphrase
from clear.config import Config
from clear.db import open_db
from clear.interpret.settings import load_settings, save_settings
from clear.migrate import migrate
from clear.stores import Store, db_path
from tests.acceptance.ask_bench import WorkerStub
from tests.unit.interpret_helpers import MADE_UP_KEY, MADE_UP_KEY_2, seed_catalog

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
