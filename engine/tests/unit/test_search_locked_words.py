"""Locked words live in locked.db, written by the api; the api never writes index.db
(Phase 4 Task 2). Every text here is made up (FR-21.10)."""

import ast
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

import clear.api
from clear.api.app import create_app, start_stores
from clear.auth import set_passphrase
from clear.config import Config
from clear.db import open_db
from clear.migrate import migrate
from clear.search import vectors
from clear.search.words import fts_drift, search_locked
from clear.stores import Store, db_path
from tests.unit.backup_helpers import Installation, build

PASSPHRASE = "made-up passphrase for tests"  # noqa: S105 - test material


@pytest.fixture
def inst(tmp_path: Path) -> Installation:
    cfg = replace(Config(), data_root=tmp_path / "data", cycle_seconds=1)
    build(cfg)
    return Installation(cfg=cfg, ident=tmp_path / "none", scratch=tmp_path / "scratch")


@pytest.fixture
def locked(inst: Installation) -> Iterator[sqlite3.Connection]:
    conn = open_db(db_path(inst.cfg, Store.LOCKED))
    yield conn
    conn.close()


@pytest.fixture
def holdings(inst: Installation) -> Iterator[sqlite3.Connection]:
    conn = open_db(db_path(inst.cfg, Store.HOLDINGS))
    yield conn
    conn.close()


def _count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])  # noqa: S608


def test_locked_words_found_by_the_api_and_gone_on_retract(
    inst: Installation, locked: sqlite3.Connection
) -> None:
    item = inst.capture(text="Made-up locked note: salainen kaktus ja ruusu.", locked=True)
    other = inst.capture(text="Made-up locked note: tulppaani.", locked=True)
    assert search_locked(locked, "kaktus", limit=10) == [item.id]
    assert search_locked(locked, "KAKTUS ruusu", limit=10) == [item.id]
    assert search_locked(locked, '"* NEAR OR', limit=10) == []
    inst.retract(item.id)
    assert search_locked(locked, "kaktus", limit=10) == []
    assert search_locked(locked, "tulppaani", limit=10) == [other.id]
    assert _count(locked, "locked_words_item") == 1


def test_holdings_locked_words_stay_empty(
    inst: Installation, holdings: sqlite3.Connection, locked: sqlite3.Connection
) -> None:
    own = inst.capture(text="Made-up own note: kaktus.")
    inst.capture(text="Made-up locked note: kaktus.", locked=True)
    inst.capture(data=b"\x89PNG made-up locked picture", locked=True)
    inst.retract(own.id)
    inst.capture(text="Made-up own note two: ruusu.")
    assert _count(holdings, "locked_words") == 0
    assert _count(holdings, "locked_words_item") == 0
    assert _count(locked, "locked_words_item") == 1  # the text, not the picture


def test_api_start_rebuilds_locked_words_when_counts_differ(
    inst: Installation, locked: sqlite3.Connection
) -> None:
    item = inst.capture(text="Made-up locked note: kameleontti.", locked=True)
    locked.execute("INSERT INTO locked_words (locked_words) VALUES ('delete-all')")
    locked.execute("DELETE FROM locked_words_item")
    assert search_locked(locked, "kameleontti", limit=5) == []
    start_stores(inst.cfg)
    assert search_locked(locked, "kameleontti", limit=5) == [item.id]


def test_api_start_recreates_locked_words_past_a_fifth_deleted(
    inst: Installation, locked: sqlite3.Connection
) -> None:
    """0.4.2: a contentless-delete table keeps deleted rows in bm25's totals. Locked words are
    only ever deleted by a retract; the api's start, when no capture can run, starts the
    totals again once deleted rows pass a fifth of the live ones."""
    items = [
        inst.capture(text=f"Made-up locked note {i}: kameleontti.", locked=True) for i in range(5)
    ]
    for item in items[:2]:
        inst.retract(item.id)
    assert fts_drift(locked, "locked_words") == (2, 3)
    start_stores(inst.cfg)
    assert fts_drift(locked, "locked_words") == (0, 3)
    assert set(search_locked(locked, "kameleontti", limit=10)) == {i.id for i in items[2:]}


def test_api_start_leaves_locked_words_below_a_fifth_deleted(
    inst: Installation, locked: sqlite3.Connection
) -> None:
    items = [
        inst.capture(text=f"Made-up locked note {i}: kameleontti.", locked=True) for i in range(6)
    ]
    inst.retract(items[0].id)
    assert fts_drift(locked, "locked_words") == (1, 5)  # a fifth exactly, not past it
    start_stores(inst.cfg)
    assert fts_drift(locked, "locked_words") == (1, 5)
    assert set(search_locked(locked, "kameleontti", limit=10)) == {i.id for i in items[1:]}


def _target(database: Any, uri: bool) -> tuple[Path, bool]:
    text = str(database)
    if uri and text.startswith("file:"):
        parts = urlsplit(text)
        return Path(parts.path), parse_qs(parts.query).get("mode", [""])[0] == "ro"
    return Path(text), False


def test_api_never_opens_the_index_writable(
    inst: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = inst.cfg
    # The worker made the index first, as in production.
    index = open_db(db_path(cfg, Store.INDEX))
    migrate(index, Store.INDEX)
    vectors.load(index)
    vectors.ensure_table(index)
    index.close()
    ops = open_db(db_path(cfg, Store.OPS))
    set_passphrase(ops, PASSPHRASE)
    ops.close()
    folder = db_path(cfg, Store.INDEX).parent.resolve()
    opened: list[tuple[Path, bool]] = []
    real_connect = sqlite3.connect

    def connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        path, ro = _target(database, bool(kwargs.get("uri")))
        if path.resolve().is_relative_to(folder):
            opened.append((path, ro))
        conn: sqlite3.Connection = real_connect(database, *args, **kwargs)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    app_cfg = replace(cfg, ask_url="http://127.0.0.1:9")  # no worker: it is not needed here
    with TestClient(create_app(app_cfg), base_url="https://testserver") as c:
        assert c.post("/v1/session", json={"passphrase": PASSPHRASE}).status_code == 204
        made = c.post("/v1/captures", data={"text": "Made-up note: koivu."}).json()
        c.post("/v1/captures", data={"text": "Made-up locked: kuusi.", "locked": "true"})
        for path in (
            "/v1/items",
            f"/v1/items/{made['id']}",
            f"/v1/items/{made['id']}/interpretation",
            "/v1/status",
            "/v1/interpretation",
            "/v1/entities",
        ):
            assert c.get(path).status_code == 200, path
        assert c.get("/v1/entities/1").status_code == 404
        assert c.get("/v1/search", params={"q": "koivu"}).status_code == 200
        assert c.post("/v1/ask", json={"question": "koivu"}).status_code == 200
        r = c.post("/v1/ask/summary", json={"question": "koivu", "passage_ids": [1]})
        assert r.status_code == 200
        assert c.delete(f"/v1/items/{made['id']}").status_code == 204
    # Phase 4 Task 3 (controller ruling 1): the api does open the index now, so this watch has
    # something to catch. Every open of it was read-only.
    assert [p for p, ro in opened if p.name == "index.db"], "the api never opened the index"
    assert [p for p, ro in opened if not ro] == []
    # Statically too: no api module opens the index but read-only, or loads sqlite-vec.
    for src in Path(clear.api.__file__).parent.glob("*.py"):
        text = src.read_text(encoding="utf-8")
        assert "sqlite_vec" not in text and "vectors" not in text, src.name
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and "Store.INDEX" in ast.unparse(node):
                call = ast.unparse(node)
                if call.startswith("open_db("):
                    assert "readonly=True" in call, (src.name, call)


def test_api_start_sets_search_embed_from_once(inst: Installation) -> None:
    from clear.interpret.settings import load_settings

    start_stores(inst.cfg)
    ops = open_db(db_path(inst.cfg, Store.OPS))
    try:
        first = load_settings(ops).embed_from
        assert first is not None
        start_stores(inst.cfg)
        assert load_settings(ops).embed_from == first
    finally:
        ops.close()


def test_the_api_index_connection_refuses_writes(inst: Installation) -> None:
    """A second fence behind mode=ro: the api's index connection is query-only too."""
    from clear.api.routes import RequestDb

    index = open_db(db_path(inst.cfg, Store.INDEX))
    migrate(index, Store.INDEX)
    index.close()
    db = RequestDb(inst.cfg)
    try:
        conn = db.index()
        assert conn is not None
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO index_mark (name, value) VALUES ('x', 'y')")
        with pytest.raises(ValueError):
            db.conn(Store.INDEX)  # never writable: the only way in is index()
    finally:
        db._close()
        db._executor.shutdown(wait=False)


def _store_bytes(folder: Path) -> bytes:
    return b"".join(f.read_bytes() for f in sorted(folder.iterdir()) if f.is_file())


def test_retracted_locked_words_leave_the_file(inst: Installation) -> None:
    """Phase 4 review I3. A DELETE on a contentless-delete FTS5 table only adds a tombstone;
    the postings stay until a merge (sqlite.org/fts5.html, 'deletemerge'). The retract
    merges the table ('optimize') and secure_delete zeroes the freed pages."""
    word = b"qqvorpalkaktus"
    item = inst.capture(text="Made-up locked note: qqvorpalkaktus ja ruusu.", locked=True)
    inst.capture(text="Made-up locked note: tulppaani.", locked=True)
    path = db_path(inst.cfg, Store.LOCKED)

    def on_disk() -> bytes:
        conn = open_db(path)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        return _store_bytes(path.parent)

    assert word in on_disk(), "not vacuous: the token is stored before the retract"
    inst.retract(item.id)
    assert word not in on_disk()
