import re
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
    assert migrate(c, Store.OPS) == [
        "0001_init",
        "0002_models",
        "0003_reasoning",
        "0004_ask",
        "0005_remind",
    ]


def test_migrate_is_idempotent(tmp_path: Path) -> None:
    c = open_db(tmp_path / "ops.db")
    first = migrate(c, Store.OPS)
    assert first and migrate(c, Store.OPS) == []


def test_applied_at_is_utc_z(tmp_path: Path) -> None:
    c = open_db(tmp_path / "ops.db")
    migrate(c, Store.OPS)
    assert c.execute("select applied_at from schema_migrations").fetchone()[0].endswith("Z")


def test_index_store_holds_the_search_tables_and_no_text_column(tmp_path: Path) -> None:
    """Phase 1 recorded version 1 with no table; Phase 4 adds the search index (Task 2)."""
    c = open_db(tmp_path / "index.db")
    assert migrate(c, Store.INDEX) == ["0001_init", "0002_search", "0003_entities"]
    require_schema(c, Store.INDEX)
    tables = {r[0] for r in c.execute("select name from sqlite_master where type = 'table'")}
    assert {
        "passage",
        "passage_words",
        "passage_grams",
        "fact_entry",
        "fact_words",
        "indexed_item",
        "index_mark",
        "entity",
        "entity_item",
    } <= tables
    # The plain tables hold offsets and ids only: no column could hold the owner's text. A
    # person or place is kept by the digest of its folded name, never the name (Task 5).
    for t in ("passage", "fact_entry", "indexed_item", "entity", "entity_item"):
        cols = {r[1] for r in c.execute(f"pragma table_info({t})")}
        assert not cols & {"text", "name", "value"}, t
    for t in ("passage_words", "passage_grams", "fact_words"):
        sql = c.execute("select sql from sqlite_master where name = ?", (t,)).fetchone()[0]
        assert "content=''" in sql and "contentless_delete=1" in sql, t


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


def _rows(c: sqlite3.Connection, sql: str) -> list[tuple[object, ...]]:
    return [tuple(r) for r in c.execute(sql).fetchall()]


def _phase_1_holdings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    """A holdings database as Phase 1 left it: only 0001 applied, with some data."""
    real = migrate_mod.MIGRATIONS_ROOT
    r = tmp_path / "migs"
    (r / "base").mkdir(parents=True)
    (r / "base" / "0001_base.sql").write_text(
        (real / "base" / "0001_base.sql").read_text(encoding="utf-8"), encoding="utf-8"
    )
    monkeypatch.setattr(migrate_mod, "MIGRATIONS_ROOT", r)
    c = open_db(tmp_path / "holdings.db")
    assert migrate(c, Store.HOLDINGS) == ["0001_base"]
    for n in range(5):
        form = "text" if n < 3 else "image"
        c.execute(
            "insert into item (id, form, layer, layer_basis, origin, actor, captured_at, "
            "recorded_at, client_capture_id) values (?,?,?,?,?,?,?,?,?)",
            (f"i{n}", form, "own", "b", "owner", "owner", "2026-12-01T00:00:00Z",
             "2026-12-01T00:00:01Z", f"c{n}" if n else None),
        )  # fmt: skip
        if n < 3:
            c.execute("insert into original values (?, ?, NULL, 'text/plain', 1)", (f"i{n}", "x"))
        else:
            c.execute(
                "insert into original values (?, NULL, ?, 'image/png', 9)", (f"i{n}", f"{n}" * 64)
            )
    monkeypatch.setattr(migrate_mod, "MIGRATIONS_ROOT", real)
    return c


_PHASE_1_ITEMS = (
    "select id, form, layer, layer_basis, layer_confirmed, origin, actor, captured_at, "
    "recorded_at, client_capture_id from item order by id"
)


def test_fr_21_13_rebuild_keeps_every_item_and_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = _phase_1_holdings(tmp_path, monkeypatch)
    items = _rows(c, _PHASE_1_ITEMS)
    originals = _rows(c, "select * from original order by item_id")
    assert len(items) == 5 and len(originals) == 5
    assert migrate(c, Store.HOLDINGS) == [
        "0002_import",
        "0003_interpret",
        "0004_supersede",
        "0005_state_version",
        "0006_locked_words",
        "0007_actions",
    ]
    assert _rows(c, _PHASE_1_ITEMS) == items
    assert _rows(c, "select * from original order by item_id") == originals
    unbatched = c.execute("select count(*) from item where import_batch_id is not null")
    assert unbatched.fetchone()[0] == 0
    assert c.execute("pragma foreign_key_check").fetchall() == []
    assert c.execute("pragma foreign_keys").fetchone()[0] == 1
    assert (tmp_path / "holdings.db.pre-migration").exists()
    c.execute("insert into item (id, form, layer, layer_basis, origin, actor, captured_at, "
              "recorded_at) values ('d', 'document', 'own', 'b', 'o', 'o', 't', 't')")  # fmt: skip
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("insert into item (id, form, layer, layer_basis, origin, actor, captured_at, "
                  "recorded_at) values ('z', 'video', 'own', 'b', 'o', 'o', 't', 't')")  # fmt: skip


def test_dr_1_originals_still_immutable_after_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = _phase_1_holdings(tmp_path, monkeypatch)
    migrate(c, Store.HOLDINGS)
    with pytest.raises(sqlite3.IntegrityError, match="never edited"):
        c.execute("update original set text = 'y'")


def test_foreign_key_violation_rolls_the_migration_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = tmp_path / "migs"
    (r / "ops").mkdir(parents=True)
    (r / "ops" / "0001_one.sql").write_text(
        "create table p (id integer primary key);create table ch (p_id integer references p(id));"
    )
    (r / "ops" / "0002_bad.sql").write_text(
        "-- clear: foreign-keys-off\ninsert into ch values (99);\ncreate table later (x integer);"
    )
    monkeypatch.setattr(migrate_mod, "MIGRATIONS_ROOT", r)
    c = open_db(tmp_path / "ops.db")
    # Version 1 first, then offer 0002.
    (r / "ops" / "0002_bad.sql").rename(r / "bad.keep")
    migrate(c, Store.OPS)
    (r / "bad.keep").rename(r / "ops" / "0002_bad.sql")
    with pytest.raises(SchemaMismatch, match="foreign key"):
        migrate(c, Store.OPS)
    assert versions(c) == [1]
    assert c.execute("select count(*) from ch").fetchone()[0] == 0
    assert not c.execute("select 1 from sqlite_master where name = 'later'").fetchone()
    assert c.execute("pragma foreign_keys").fetchone()[0] == 1
    assert not c.in_transaction


def _phase_2_holdings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    """A holdings database as Phase 2 left it: 0001 and 0002 applied, with items of a batch."""
    real = migrate_mod.MIGRATIONS_ROOT
    r = tmp_path / "migs"
    (r / "base").mkdir(parents=True)
    for name in ("0001_base.sql", "0002_import.sql"):
        (r / "base" / name).write_text(
            (real / "base" / name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    monkeypatch.setattr(migrate_mod, "MIGRATIONS_ROOT", r)
    c = open_db(tmp_path / "holdings.db")
    assert migrate(c, Store.HOLDINGS) == ["0001_base", "0002_import"]
    c.execute(
        "insert into import_batch (id, name, layer, status, started_at, beat_at, engine) "
        "values ('b1', 'made-up', 'own', 'complete', 't', 't', 'e')"
    )
    for n in range(4):
        c.execute(
            "insert into item (id, form, layer, layer_basis, origin, actor, captured_at, "
            "recorded_at, import_batch_id) values (?,'text','own','b','o','o','t','t',?)",
            (f"i{n}", "b1" if n else None),
        )
        c.execute("insert into original values (?, ?, NULL, 'text/plain', 1)", (f"i{n}", "x"))
    c.execute(
        "insert into import_entry (batch_id, rel_path, outcome, item_id) "
        "values ('b1', 'a.md', 'imported', 'i1')"
    )
    c.execute("insert into item_link values ('i1', 'i2', 'attachment')")
    monkeypatch.setattr(migrate_mod, "MIGRATIONS_ROOT", real)
    return c


_COUNTED = ("item", "original", "change", "import_batch", "import_entry", "item_link")


def _counts(c: sqlite3.Connection) -> dict[str, int]:
    return {t: c.execute(f"select count(*) from {t}").fetchone()[0] for t in _COUNTED}  # noqa: S608


def test_fr_21_13_0003_keeps_every_item(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c = _phase_2_holdings(tmp_path, monkeypatch)
    before = _counts(c)
    items = _rows(c, "select * from item order by id")
    assert migrate(c, Store.HOLDINGS) == [
        "0003_interpret",
        "0004_supersede",
        "0005_state_version",
        "0006_locked_words",
        "0007_actions",
    ]
    assert _counts(c) == before
    assert _rows(c, "select * from item order by id") == items
    assert c.execute("pragma foreign_key_check").fetchall() == []
    assert (tmp_path / "holdings.db.pre-migration").exists()
    columns = {r[1] for r in c.execute("pragma table_info(proposal)")}
    assert "language" in columns  # pre-flight F9: the item's language, from DeriveProposal
    assert "superseded_by" in columns  # Task 6 review I3: a revert restores what it replaced
    assert "superseded_by" in {r[1] for r in c.execute("pragma table_info(reading)")}


@pytest.fixture
def migrated(tmp_path: Path) -> sqlite3.Connection:
    c = open_db(tmp_path / "holdings" / "holdings.db")
    migrate(c, Store.HOLDINGS)
    return c


def test_con_6_no_table_names_an_artifact_outside_the_rule(migrated: sqlite3.Connection) -> None:
    allowed_tables = {"change", "import_entry"}  # identifiers of what changed, not references
    named = [
        (t, col)
        for (t,) in migrated.execute(
            "select name from sqlite_master where type = 'table' and name not like 'sqlite_%'"
        ).fetchall()
        for (col,) in migrated.execute("select name from pragma_table_info(?)", (t,)).fetchall()
        if "digest" in col.lower() and t not in allowed_tables
    ]
    assert named == [("original", "artifact_digest")], (
        "a new artifact reference must be added to _REFERENCED in items.py"
    )


def test_phase_2_carry_indexes_exist(migrated: sqlite3.Connection) -> None:
    names = {r[0] for r in migrated.execute("select name from sqlite_master where type = 'index'")}
    assert {"import_entry_by_item", "import_entry_by_same_as", "item_link_by_to"} <= names


@pytest.mark.parametrize("store", [Store.HOLDINGS, Store.LOCKED])
def test_every_key_a_delete_follows_is_indexed(tmp_path: Path, store: Store) -> None:
    # A cascaded (or set-null) delete looks up children by the key; with no index on it, a
    # large import revert scans each child table once per item while holding the write lock.
    c = open_db(tmp_path / store.value / f"{store.value}.db")
    migrate(c, store)
    tables = [
        r[0]
        for r in c.execute(
            "select name from sqlite_master where type = 'table' and name not like 'sqlite_%'"
        )
    ]
    unindexed = []
    for t in tables:
        leading = {
            col
            for (idx,) in c.execute("select name from pragma_index_list(?)", (t,))
            for (col,) in c.execute("select name from pragma_index_info(?) where seqno = 0", (idx,))
        }
        for fk in c.execute(
            'select "from", on_delete from pragma_foreign_key_list(?)', (t,)
        ).fetchall():
            if fk[1] in ("CASCADE", "SET NULL") and fk[0] not in leading:
                unindexed.append(f"{t}.{fk[0]}")
    assert unindexed == []


def test_interpretation_tables_exist_in_locked_too(tmp_path: Path) -> None:
    c = open_db(tmp_path / "locked" / "locked.db")
    assert migrate(c, Store.LOCKED)[-1] == "0007_actions"
    tables = {r[0] for r in c.execute("select name from sqlite_master where type = 'table'")}
    assert {"proposal", "reading", "fact", "item_flag", "interpret_state"} <= tables
    assert "proposed_action" in tables  # one schema; filled only in holdings


def _model_call(c: sqlite3.Connection, *, point: str = "derive", outcome: str = "ok") -> None:
    c.execute(
        "insert into model_call (id, at, point, key_slot, model, outcome, cost_usd, cost_basis, "
        "seconds) values (?, 't', ?, 'first', 'made-up/model', ?, 0.0, 'none', 0.1)",
        (f"{point}-{outcome}", point, outcome),
    )


def test_ops_0002_tables(tmp_path: Path) -> None:
    c = open_db(tmp_path / "ops.db")
    migrate(c, Store.OPS)
    _model_call(c)
    with pytest.raises(sqlite3.IntegrityError):
        _model_call(c, point="summarise")
    with pytest.raises(sqlite3.IntegrityError):
        _model_call(c, outcome="maybe")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("insert into key_status values ('first', 'fine', 't')")
    c.execute(
        "insert into model_catalog values ('first', 'made-up/model', 0.000001, 0.000002, "
        "'[\"text\"]', 1, 't', NULL)"
    )
    assert c.execute("select count(*) from model_call").fetchone()[0] == 1


def test_ops_0003_reasoning_effort(tmp_path: Path) -> None:
    c = open_db(tmp_path / "ops.db")
    migrate(c, Store.OPS)
    sql = (
        "insert into model_catalog (key_slot, model, input_modalities, structured_outputs, "
        "fetched_at, reasoning_effort) values ('main', ?, '[]', 1, 't', ?)"
    )
    c.execute(sql, ("a/b", "low"))
    c.execute(sql, ("a/c", None))
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(sql, ("a/d", "lots"))


def test_ops_0002_records_when_interpretation_starts(tmp_path: Path) -> None:
    # Pre-flight F10: written once by the migration, in the six-digit form recorded_at uses.
    c = open_db(tmp_path / "ops.db")
    migrate(c, Store.OPS)
    (value,) = c.execute("select value from setting where key = 'interpret.from'").fetchone()
    assert re.fullmatch(r'"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z"', value), value
