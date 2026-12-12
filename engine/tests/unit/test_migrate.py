import sqlite3
from pathlib import Path

import pytest

import clear.migrate as migrate_mod
from clear.db import open_db
from clear.migrate import SchemaMismatch, SchemaTooNew, migrate, require_schema
from clear.stores import Store


def versions(c: sqlite3.Connection) -> list[int]:
    return [r[0] for r in c.execute("select version from schema_migrations order by version")]


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    r = tmp_path / "migs"
    (r / "ops").mkdir(parents=True)
    (r / "ops" / "0001_one.sql").write_text("create table a (x integer);")
    monkeypatch.setattr(migrate_mod, "MIGRATIONS_ROOT", r)
    return r


def test_shipped_ops_migration_applies(tmp_path: Path) -> None:
    c = open_db(tmp_path / "ops.db")
    assert migrate(c, Store.OPS) == ["0001_init"]


def test_migrate_is_idempotent(tmp_path: Path) -> None:
    c = open_db(tmp_path / "ops.db")
    first = migrate(c, Store.OPS)
    assert first and migrate(c, Store.OPS) == []


def test_applied_at_is_utc_z(tmp_path: Path) -> None:
    c = open_db(tmp_path / "ops.db")
    migrate(c, Store.OPS)
    assert c.execute("select applied_at from schema_migrations").fetchone()[0].endswith("Z")


def test_index_store_records_version_one_and_creates_no_tables(tmp_path: Path) -> None:
    c = open_db(tmp_path / "index.db")
    assert migrate(c, Store.INDEX) == ["0001_init"]
    require_schema(c, Store.INDEX)
    tables = [r[0] for r in c.execute("select name from sqlite_master where type = 'table'")]
    assert tables == ["schema_migrations"]


def test_store_without_a_set_folder_has_zero_migrations(root: Path, tmp_path: Path) -> None:
    c = open_db(tmp_path / "index.db")
    assert migrate(c, Store.INDEX) == []
    require_schema(c, Store.INDEX)


def test_fr_21_11_older_engine_refuses_newer_data(tmp_path: Path) -> None:
    c = open_db(tmp_path / "ops.db")
    migrate(c, Store.OPS)
    c.execute("insert into schema_migrations values (9999, 'future', '2030-01-01T00:00:00Z')")
    c.commit()
    before = (tmp_path / "ops.db").read_bytes()
    with pytest.raises(SchemaTooNew, match="newer") as e:
        migrate(c, Store.OPS)
    assert "upgrade" in str(e.value).lower()
    assert (tmp_path / "ops.db").read_bytes() == before
    assert not (tmp_path / "ops.db.pre-migration").exists()


def test_fr_21_13_upgrade_snapshots_first_and_reports(tmp_path: Path, root: Path) -> None:
    c = open_db(tmp_path / "ops.db")
    assert migrate(c, Store.OPS) == ["0001_one"]
    assert not (tmp_path / "ops.db.pre-migration").exists()  # fresh store: nothing to protect
    c.execute("insert into a values (42)")
    (root / "ops" / "0002_two.sql").write_text("create table b (y integer);")
    assert migrate(c, Store.OPS) == ["0002_two"]
    snap = sqlite3.connect(tmp_path / "ops.db.pre-migration")
    assert snap.execute("select x from a").fetchall() == [(42,)]
    assert snap.execute("select max(version) from schema_migrations").fetchone()[0] == 1
    snap.close()
    assert versions(c) == [1, 2]


def test_failed_migration_leaves_store_at_previous_version(tmp_path: Path, root: Path) -> None:
    c = open_db(tmp_path / "ops.db")
    migrate(c, Store.OPS)
    (root / "ops" / "0002_bad.sql").write_text(
        "create table b (y integer);\ninsert into b values (1);\nthis is not sql;"
    )
    with pytest.raises(sqlite3.Error):
        migrate(c, Store.OPS)
    assert versions(c) == [1]
    assert c.execute("select count(*) from sqlite_master where name = 'b'").fetchone()[0] == 0
    assert not c.in_transaction


def test_require_schema(tmp_path: Path, root: Path) -> None:
    c = open_db(tmp_path / "ops.db")
    with pytest.raises(SchemaMismatch, match="ops"):
        require_schema(c, Store.OPS)
    migrate(c, Store.OPS)
    require_schema(c, Store.OPS)
    (root / "ops" / "0002_two.sql").write_text("select 1;")
    with pytest.raises(SchemaMismatch) as e:
        require_schema(c, Store.OPS)
    assert "1" in str(e.value) and "2" in str(e.value)
