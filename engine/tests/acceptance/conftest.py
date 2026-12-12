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
from clear.migrate import migrate
from clear.stores import Store, db_path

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
    return replace(Config(), data_root=data_root, **overrides)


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
