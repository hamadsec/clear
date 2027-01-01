import io
import re
import sqlite3
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import clear
from clear.artifacts import ArtifactMissing, ArtifactStore
from clear.db import open_db
from clear.items import Item, ItemStore, artifact_referenced, referenced_artifacts
from clear.layers import Actor
from clear.migrate import migrate
from clear.stores import Store

ID = str(uuid.uuid7())
OWNER = Actor("owner", "owner")


def make_item(**overrides: Any) -> Item:
    base = Item(
        id=ID,
        form="text",
        layer="own",
        layer_basis="captured by the owner",
        layer_confirmed=False,
        origin="owner",
        actor="owner",
        captured_at="2026-12-01T10:00:00Z",
        recorded_at="2026-12-01T10:00:05Z",
        text="hello",
        artifact_digest=None,
        media_type="text/plain",
        byte_size=5,
        client_capture_id=None,
    )
    return replace(base, **overrides)


@pytest.fixture
def store(tmp_path: Path) -> ItemStore:
    conn = open_db(tmp_path / "holdings.db")
    migrate(conn, Store.HOLDINGS)
    return ItemStore(conn, ArtifactStore(tmp_path / "artifacts"))


def _put(store: ItemStore, data: bytes) -> str:
    digest, _ = store.artifacts.put(io.BytesIO(data), max_bytes=10**6)
    return digest


def _image(digest: str, size: int, **kw: Any) -> Item:
    return make_item(
        form="image",
        text=None,
        artifact_digest=digest,
        media_type="image/png",
        byte_size=size,
        **kw,
    )


def test_fr_8_1_text_comes_back_exactly(store: ItemStore) -> None:
    s = "Lasku 12,50 € erääntyy 3.1.2027\nیہ اردو ہے\n\tend  \u200f\U0001f600" + "x" * 200_000
    store.insert(make_item(text=s))
    got = store.get(ID)
    assert got is not None
    assert got.text == s


def test_dr_1_original_cannot_be_updated(store: ItemStore) -> None:
    store.insert(make_item(text="a"))
    with pytest.raises(sqlite3.IntegrityError, match="never edited"):
        store.conn.execute("update original set text = 'b'")


def test_dr_3_both_times_kept(store: ItemStore) -> None:
    store.insert(make_item(captured_at="2026-11-30T08:00:00Z", recorded_at="2026-12-01T09:00:00Z"))
    got = store.get(ID)
    assert got is not None
    assert got.captured_at == "2026-11-30T08:00:00Z"
    assert got.recorded_at == "2026-12-01T09:00:00Z"
    assert got.layer_confirmed is False


def test_original_is_text_or_artifact_never_both(store: ItemStore) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.insert(make_item(text="a", artifact_digest="a" * 64))
    with pytest.raises(sqlite3.IntegrityError):
        store.insert(make_item(text=None, artifact_digest=None))
    assert store.get(ID) is None
    assert not store.conn.in_transaction


def test_nfr_7_1_insert_and_retract_are_recorded(store: ItemStore) -> None:
    store.insert(make_item(text="a"))
    assert store.retract(ID, OWNER) is True
    rows = store.changes(ID)
    assert [r["op"] for r in rows] == ["capture.create", "item.retract"]
    assert all(r["mechanism"] == "code" and r["actor"] == "owner" for r in rows)
    assert store.get(ID) is None
    assert store.conn.execute("select count(*) from original").fetchone()[0] == 0


def test_changes_come_in_the_order_they_were_recorded(
    store: ItemStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The history is the order of recording, not of the wall clock: a clock stepped back
    between two changes (a container's clock being corrected) must not swap them. This is
    what made test_import_revert's test_nfr_7_1_revert_is_recorded fail now and then."""
    import clear.items as items_module

    stamps = iter(["2026-12-01T10:00:05.000200Z", "2026-12-01T10:00:05.000100Z"])
    monkeypatch.setattr(items_module, "_now", lambda: next(stamps))
    store.insert(make_item(text="a"))
    assert store.retract(ID, OWNER) is True
    assert [r["op"] for r in store.changes(ID)] == ["capture.create", "item.retract"]


def test_retract_absent_returns_false_and_writes_nothing(store: ItemStore) -> None:
    assert store.retract(ID, OWNER) is False
    assert store.changes(ID) == []


def test_con_6_5_last_reference_removes_artifact(store: ItemStore) -> None:
    digest = _put(store, b"same bytes")
    id2 = str(uuid.uuid7())
    store.insert(_image(digest, 10))
    store.insert(_image(digest, 10, id=id2))
    assert store.retract(ID, OWNER) is True
    assert store.artifacts.path(digest).exists()
    assert store.retract(id2, OWNER) is True
    assert not store.artifacts.path(digest).exists()
    assert [r["digest"] for r in store.changes(id2)] == [digest, digest]


def test_list_is_newest_first_and_pages(store: ItemStore) -> None:
    ids = [str(uuid.uuid7()) for _ in range(5)]
    for i in ids:
        store.insert(make_item(id=i))
    seen: list[str] = []
    before: str | None = None
    while page := store.list(before=before, limit=2):
        seen += [i.id for i in page]
        before = page[-1].id
    assert seen == sorted(ids, reverse=True)


def test_same_client_capture_id_is_rejected_by_the_database(store: ItemStore) -> None:
    store.insert(make_item(client_capture_id="c1"))
    with pytest.raises(sqlite3.IntegrityError):
        store.insert(make_item(id=str(uuid.uuid7()), client_capture_id="c1"))
    found = store.by_client_capture_id("c1")
    assert found is not None
    assert found.id == ID
    assert store.by_client_capture_id("nope") is None


def test_insert_of_missing_artifact_is_refused_and_writes_nothing(store: ItemStore) -> None:
    with pytest.raises(ArtifactMissing):
        store.insert(_image("b" * 64, 3))
    assert store.get(ID) is None
    assert store.changes(ID) == []
    assert not store.conn.in_transaction


class _FailingCommit:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        if sql == "COMMIT":
            raise sqlite3.OperationalError("injected commit failure")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def test_retract_with_failed_commit_keeps_item_and_file(store: ItemStore) -> None:
    digest = _put(store, b"keep me")
    store.insert(_image(digest, 7))
    real = store.conn
    store.conn = _FailingCommit(real)  # type: ignore[assignment]
    with pytest.raises(sqlite3.OperationalError, match="injected"):
        store.retract(ID, OWNER)
    store.conn = real
    assert not real.in_transaction
    assert store.get(ID) is not None
    assert store.artifacts.path(digest).exists()
    store.artifacts.verify(digest)
    assert list((store.artifacts.root / "tmp").iterdir()) == []


def test_retract_then_insert_of_same_digest_needs_a_new_put(store: ItemStore) -> None:
    digest = _put(store, b"gone soon")
    store.insert(_image(digest, 9))
    assert store.retract(ID, OWNER) is True
    assert list((store.artifacts.root / "tmp").iterdir()) == []
    with pytest.raises(ArtifactMissing):
        store.insert(_image(digest, 9, id=str(uuid.uuid7())))
    assert store.conn.execute("select count(*) from original").fetchone()[0] == 0
    _put(store, b"gone soon")
    store.insert(_image(digest, 9, id=str(uuid.uuid7())))


def test_recover_restores_a_file_set_aside_by_a_crashed_retract(store: ItemStore) -> None:
    digest = _put(store, b"survivor")
    store.insert(_image(digest, 8))
    aside = store.artifacts.set_aside(digest)  # the process dies here; the db rolled back
    assert aside is not None
    reopened = ItemStore(store.conn, store.artifacts)
    reopened.recover()  # as the api does once at start
    assert store.artifacts.path(digest).exists()
    store.artifacts.verify(digest)
    assert not aside.exists()
    assert reopened.get(ID) is not None


def test_recover_counts_restored_files(store: ItemStore) -> None:
    digest = _put(store, b"count me")
    store.insert(_image(digest, 8))
    store.artifacts.set_aside(digest)
    assert store.recover() == 1
    assert store.recover() == 0


def test_recover_deletes_a_set_aside_file_nothing_references(store: ItemStore) -> None:
    digest = _put(store, b"orphan")
    aside = store.artifacts.set_aside(digest)
    assert aside is not None
    ItemStore(store.conn, store.artifacts).recover()
    assert not aside.exists()
    assert not store.artifacts.path(digest).exists()


def test_retract_failure_is_not_masked_by_a_failed_restore(
    store: ItemStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest = _put(store, b"stubborn")
    store.insert(_image(digest, 8))

    def broken(digest: str, aside: Path) -> None:
        raise OSError("disk gone")

    real = store.conn
    store.conn = _FailingCommit(real)  # type: ignore[assignment]
    monkeypatch.setattr(store.artifacts, "restore", broken)
    with pytest.raises(sqlite3.OperationalError, match="injected") as info:
        store.retract(ID, OWNER)
    assert "disk gone" in "".join(info.value.__notes__)
    assert not real.in_transaction
    assert real.execute("select count(*) from item").fetchone()[0] == 1


def test_recover_false_leaves_set_aside_files_alone(store: ItemStore) -> None:
    # A per-request store must not touch a file another request's retract has set aside.
    digest = _put(store, b"mid-retract")
    store.insert(_image(digest, 11))
    aside = store.artifacts.set_aside(digest)
    assert aside is not None
    ItemStore(store.conn, store.artifacts, recover=False)
    assert aside.exists()
    assert not store.artifacts.path(digest).exists()


def _batch(store: ItemStore, status: str) -> None:
    store.conn.execute(
        "insert into import_batch (id, name, layer, status, started_at, beat_at, engine) "
        "values ('b1', 'n', 'own', ?, 't', 't', 'e')",
        (status,),
    )


def test_document_and_file_forms_are_accepted(store: ItemStore) -> None:
    store.insert(make_item(form="document"))
    store.insert(make_item(id=str(uuid.uuid7()), form="file"))
    assert {i.form for i in store.list(before=None, limit=10)} == {"document", "file"}


def test_fr_14_7_pending_items_are_invisible(store: ItemStore) -> None:
    _batch(store, "running")
    store.insert(make_item(import_batch_id="b1"))
    store.insert(make_item(id=str(uuid.uuid7())))  # a capture made meanwhile stays visible
    assert store.get(ID) is None
    assert all(i.id != ID for i in store.list(before=None, limit=10))
    assert len(store.list(before=None, limit=10)) == 1
    got = store.get(ID, include_pending=True)
    assert got is not None and got.import_batch_id == "b1"
    store.conn.execute("update import_batch set status = 'complete'")
    assert store.get(ID) is not None
    assert ID in [i.id for i in store.list(before=None, limit=10)]


def test_insert_rows_needs_the_callers_transaction(store: ItemStore) -> None:
    from clear.db import write_tx

    with write_tx(store.conn):
        store.insert_rows(make_item(), op="import.create")
    assert store.get(ID) is not None
    assert [r["op"] for r in store.changes(ID)] == ["import.create"]
    assert store.conn.execute("select count(*) from original").fetchone()[0] == 1


def test_insert_rows_keeps_the_under_lock_artifact_check(store: ItemStore) -> None:
    from clear.db import write_tx

    with pytest.raises(ArtifactMissing), write_tx(store.conn):
        store.insert_rows(_image("a" * 64, 3), op="import.create")
    assert store.get(ID, include_pending=True) is None


def test_file_names_with_surrogate_escapes_are_stored_as_text(store: ItemStore) -> None:
    import os

    from clear.items import storable_name

    odd = os.fsdecode(b"notes/caf\xe9 \xff.txt")
    assert storable_name(odd) == "notes/caf\\xe9 \\xff.txt"
    assert storable_name("Äiti/ملاقات.md") == "Äiti/ملاقات.md"
    _batch(store, "running")
    store.conn.execute(
        "insert into import_entry (batch_id, rel_path, outcome, reason) "
        "values ('b1', ?, 'skipped', 'r')",
        (storable_name(odd),),
    )
    row = store.conn.execute("select rel_path from import_entry").fetchone()
    assert row[0] == "notes/caf\\xe9 \\xff.txt"


def test_artifact_reference_rule_is_one_helper(store: ItemStore) -> None:
    digest = _put(store, b"referenced bytes")
    stray = _put(store, b"stray bytes")
    store.insert(_image(digest, 16))
    assert artifact_referenced(store.conn, digest) is True
    assert artifact_referenced(store.conn, stray) is False
    assert referenced_artifacts(store.conn) == [digest]


def test_no_module_restates_the_artifact_reference_rule() -> None:
    # Every "is this file referenced?" question goes through clear.items.artifact_referenced
    # or referenced_artifacts; a copy elsewhere would drift when a new table references files.
    src = Path(clear.__file__).parent
    pattern = re.compile(r"FROM\s+original\s+WHERE\s+artifact_digest", re.IGNORECASE)
    offenders = [
        str(p.relative_to(src))
        for p in sorted(src.rglob("*.py"))
        if p.name != "items.py" and pattern.search(p.read_text(encoding="utf-8"))
    ]
    assert offenders == []
    assert len(pattern.findall((src / "items.py").read_text(encoding="utf-8"))) == 1


DERIVED = ("fact", "reading", "proposal", "item_flag", "interpret_state")


def add_derived(conn: sqlite3.Connection, item_id: str) -> None:
    """One made-up row in every interpretation table for `item_id`."""
    t = "2026-12-21T10:00:00.000000Z"
    rid, pid = str(uuid.uuid7()), str(uuid.uuid7())
    conn.execute(
        "insert into reading (id, item_id, kind, mechanism, text, created_at) "
        "values (?, ?, 'pdf-text', 'code', 'made-up reading', ?)",
        (rid, item_id, t),
    )
    conn.execute(
        "insert into proposal (id, item_id, vocabulary, reading_id, model, created_at, status, "
        "language, body) values (?, ?, 'derive/1', ?, 'made-up/model', ?, 'applied', 'en', '{}')",
        (pid, item_id, rid, t),
    )
    conn.execute(
        "insert into fact (id, item_id, proposal_id, reading_id, type, value, span_start, "
        "span_end, confidence, model, derived_at) "
        "values (?, ?, ?, ?, 'person', 'made-up', 0, 7, 0.9, 'made-up/model', ?)",
        (str(uuid.uuid7()), item_id, pid, rid, t),
    )
    conn.execute(
        "insert into item_flag (item_id, kind, source, proposal_id, at) "
        "values (?, 'risk', 'derive', ?, ?)",
        (item_id, pid, t),
    )
    conn.execute(
        "insert into interpret_state (item_id, status, step, updated_at) "
        "values (?, 'done', 'derive', ?)",
        (item_id, t),
    )


def derived_count(conn: sqlite3.Connection, table: str, item_id: str) -> int:
    sql = f"select count(*) from {table} where item_id = ?"  # noqa: S608 - constant names
    return int(conn.execute(sql, (item_id,)).fetchone()[0])


@pytest.fixture
def store_with_facts(store: ItemStore) -> ItemStore:
    store.insert(make_item(text="made-up note"))
    add_derived(store.conn, ID)
    return store


def test_fr_8_3_retract_removes_every_derived_row(store_with_facts: ItemStore) -> None:
    store = store_with_facts
    assert all(derived_count(store.conn, t, ID) == 1 for t in DERIVED)
    assert store.retract(ID, OWNER) is True
    for t in DERIVED:
        assert derived_count(store.conn, t, ID) == 0, t


def test_item_store_does_not_recover_unless_asked(tmp_path: Path) -> None:
    # Constructing a store writes nothing and settles nothing: recovery runs once, at api start.
    conn = open_db(tmp_path / "holdings.db")
    migrate(conn, Store.HOLDINGS)
    conn.close()
    artifacts = ArtifactStore(tmp_path / "artifacts")
    digest, _ = artifacts.put(io.BytesIO(b"made-up, mid-retract"), max_bytes=10**6)
    aside = artifacts.set_aside(digest)
    assert aside is not None
    ro = open_db(tmp_path / "holdings.db", readonly=True)
    store = ItemStore(ro, artifacts)  # a read-only connection: must not raise
    assert aside.exists()
    assert store.get(ID) is None
    ro.close()


def test_one_kind_map_serves_items_and_search(store: ItemStore) -> None:
    """M12: one kind map. `kinds_of` (search, in Python) and the list's SQL agree for every
    form, imported or not, and every kind in KINDS is reachable."""
    from clear.api import routes
    from clear.items import KINDS, kinds_of

    assert not hasattr(routes, "_kinds")  # the api derives its kinds from items.py
    _batch(store, "complete")
    made: list[Item] = []
    for form in ("text", "image", "audio", "document", "file"):
        for batch in (None, "b1"):
            item = make_item(id=str(uuid.uuid7()), form=form, import_batch_id=batch)
            store.insert(item)
            made.append(item)
    reached: set[str] = set()
    for item in made:
        kinds = kinds_of(item)
        assert kinds, item.form
        reached |= kinds
    assert reached == set(KINDS)
    for kind in KINDS:
        listed = {i.id for i in store.list(before=None, limit=100, kind=kind)}  # type: ignore[arg-type]
        assert listed == {i.id for i in made if kind in kinds_of(i)}, kind
