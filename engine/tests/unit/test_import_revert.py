"""Undoing an import as a unit, recovering interrupted ones, and sweeping stray files."""

import os
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from clear.api.app import start_stores
from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.config import Config
from clear.db import open_db
from clear.imports import batch, revert
from clear.imports.batch import ImportOptions, copy_batch, start_batch
from clear.imports.revert import (
    ImportRunning,
    NoSuchImport,
    RevertRefused,
    RevertSummary,
    batch_state,
    recover_interrupted,
    revert_batch,
    sweep_unreferenced,
)
from clear.imports.run import BatchSummary, run_import
from clear.imports.source import Group, select, walk_source
from clear.items import ItemStore
from clear.layers import Actor
from clear.stores import Store, artifact_root, db_path
from tests.unit.backup_helpers import Installation, build
from tests.unit.import_helpers import ALL, PNG, fake_mounts, make, make_corpus
from tests.unit.test_items import DERIVED, add_derived, derived_count

OWNER = Actor("owner", "owner")
NOTES: frozenset[Group] = frozenset({"notes"})


@dataclass
class Env:
    cfg: Config
    conn: sqlite3.Connection
    arts: ArtifactStore
    audit: AuditLog
    src: Path
    tmp: Path

    def run(
        self, source: Path | None = None, only: frozenset[Group] = ALL, name: str = "made-up"
    ) -> BatchSummary:
        source = source or self.src
        mounts = fake_mounts(self.tmp / f"proc-{source.name}", source)
        o = ImportOptions(name=name, layer="external", source=source, only=only)
        s = run_import(self.cfg, o, reports_dir=None, mounts_file=mounts)
        assert s.status == "complete", s.outcome
        return s

    def capture(self, *, text: str | None = None, data: bytes | None = None) -> str:
        return Installation(self.cfg, self.tmp, self.tmp).capture(text=text, data=data).id

    def visible(self) -> list[str]:
        store = ItemStore(self.conn, self.arts, recover=False)
        return [i.id for i in store.list(before=None, limit=1000)]

    def batch(self, bid: str) -> sqlite3.Row:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM import_batch WHERE id = ?", (bid,)
        ).fetchone()
        assert row is not None
        return row

    def items_of(self, bid: str) -> list[str]:
        rows = self.conn.execute("SELECT id FROM item WHERE import_batch_id = ?", (bid,))
        return [r[0] for r in rows]

    def digests(self) -> set[str]:
        return set(self.arts.digests())

    def age_beat(self, bid: str, minutes: int = 2) -> None:
        then = datetime.now(UTC) - timedelta(minutes=minutes)
        self.conn.execute(
            "UPDATE import_batch SET beat_at = ? WHERE id = ?",
            (then.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), bid),
        )

    def revert(self, bid: str, now: datetime | None = None) -> RevertSummary:
        return revert_batch(
            self.conn,
            self.arts,
            self.audit,
            batch_id=bid,
            actor=OWNER,
            now=now or datetime.now(UTC),
        )


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    cfg = replace(Config(), data_root=tmp_path / "data", timezone="Europe/Helsinki")
    build(cfg)
    conn = open_db(db_path(cfg, Store.HOLDINGS))
    audit_conn = open_db(db_path(cfg, Store.AUDIT))
    arts = ArtifactStore(artifact_root(cfg, Store.HOLDINGS))
    yield Env(
        cfg, conn, arts, AuditLog(audit_conn, "import"), make_corpus(tmp_path / "src"), tmp_path
    )
    conn.close()
    audit_conn.close()


def _stopped_batch(env: Env, monkeypatch: pytest.MonkeyPatch, after: int) -> str:
    """A batch whose copy stops (as a killed process would) after `after` files."""
    o = ImportOptions(name="made-up", layer="own", source=env.src, only=ALL)
    found = select(walk_source(env.src, env.cfg), o.only)
    bid = start_batch(env.conn, env.audit, o, found, engine="test")
    real = batch._Copy.file
    calls = 0

    def stop(self: batch._Copy, f: object) -> None:
        nonlocal calls
        calls += 1
        if calls > after:
            raise KeyboardInterrupt
        real(self, f)  # type: ignore[arg-type]

    monkeypatch.setattr(batch._Copy, "file", stop)
    with pytest.raises(KeyboardInterrupt):
        copy_batch(env.cfg, env.conn, env.arts, env.audit, bid, o, found)
    monkeypatch.setattr(batch._Copy, "file", real)
    return bid


# ----- what a revert removes, and what it keeps -----


def test_fr_14_8_revert_removes_only_the_batch(env: Env) -> None:
    before = env.capture(text="made before the import")
    s = env.run()
    later = env.capture(text="made after the import")
    r = env.revert(s.batch_id)
    assert r == RevertSummary(s.batch_id, items_removed=s.imported, artifacts_removed=5)
    assert sorted(env.visible()) == sorted([before, later])
    assert env.items_of(s.batch_id) == [] and env.digests() == set()
    assert env.batch(s.batch_id)["status"] == "reverted"


def test_fr_14_8_revert_removes_derived_rows(env: Env) -> None:
    s = env.run()
    ids = env.items_of(s.batch_id)
    assert ids
    for i in ids:
        add_derived(env.conn, i)
    env.revert(s.batch_id)
    for i in ids:
        for t in DERIVED:
            assert derived_count(env.conn, t, i) == 0, t


def test_con_6_5_shared_bytes_survive_revert(env: Env) -> None:
    s = env.run()
    photo = env.capture(data=PNG)  # the same bytes as pics/p.png and pics/copy.png
    digest = ItemStore(env.conn, env.arts, recover=False).get(photo)
    assert digest is not None and digest.artifact_digest is not None
    r = env.revert(s.batch_id)
    assert r.artifacts_removed == 4
    env.arts.verify(digest.artifact_digest)
    assert env.digests() == {digest.artifact_digest}
    assert env.visible() == [photo]


def test_review_focus_5_dependent_batch_blocks_revert(env: Env, tmp_path: Path) -> None:
    first = env.run(name="first made-up")
    other = tmp_path / "other"
    make(other / "again/same.png", PNG)  # skipped: the same content as the first batch's
    make(other / "new.png", PNG + b" new")
    second = env.run(other, name="second made-up")
    with pytest.raises(RevertRefused) as refused:
        env.revert(first.batch_id)
    # The id, as `import list` and the api show it: no clock that could differ from theirs.
    assert str(refused.value) == (
        f"Undo the import 'second made-up' ({second.batch_id}) first; it relies on this one."
    )
    assert env.batch(first.batch_id)["status"] == "complete"
    assert len(env.visible()) == first.imported + second.imported
    assert env.revert(second.batch_id).items_removed == 1
    assert env.revert(first.batch_id).items_removed == first.imported
    assert env.visible() == [] and env.digests() == set()


def test_d3_external_batch_cannot_be_undone_under_the_notes(env: Env) -> None:
    external = env.run(only=ALL - NOTES, name="made-up files")
    notes = env.run(only=NOTES, name="made-up notes")
    links = env.conn.execute("SELECT count(*) FROM item_link").fetchone()[0]
    assert links >= 1
    with pytest.raises(RevertRefused, match=r"Undo the import 'made-up notes' \("):
        env.revert(external.batch_id)
    env.revert(notes.batch_id)
    assert env.conn.execute("SELECT count(*) FROM item_link").fetchone()[0] == 0
    env.revert(external.batch_id)
    assert env.visible() == []


def test_revert_of_the_notes_leaves_the_files_batch_whole(env: Env) -> None:
    external = env.run(only=ALL - NOTES, name="made-up files")
    notes = env.run(only=NOTES, name="made-up notes")
    held = env.digests()
    env.revert(notes.batch_id)
    assert len(env.visible()) == external.imported and env.digests() == held
    for d in held:
        env.arts.verify(d)


def test_live_import_cannot_be_reverted(env: Env) -> None:
    o = ImportOptions(name="made-up", layer="own", source=env.src, only=ALL)
    found = select(walk_source(env.src, env.cfg), o.only)
    bid = start_batch(env.conn, env.audit, o, found, engine="test")  # running, beat now
    with pytest.raises(ImportRunning):
        env.revert(bid)
    env.conn.execute("UPDATE import_batch SET status = 'verifying' WHERE id = ?", (bid,))
    with pytest.raises(ImportRunning):
        env.revert(bid)
    env.conn.execute("UPDATE import_batch SET status = 'reverting' WHERE id = ?", (bid,))
    with pytest.raises(ImportRunning):  # another revert is under way (F4)
        revert_batch(
            env.conn,
            env.arts,
            env.audit,
            batch_id=bid,
            actor=OWNER,
            now=datetime.now(UTC),
            force_live=True,
        )
    assert env.batch(bid)["status"] == "reverting"


def test_run_import_may_revert_its_own_live_batch(env: Env) -> None:
    o = ImportOptions(name="made-up", layer="own", source=env.src, only=ALL)
    found = select(walk_source(env.src, env.cfg), o.only)
    bid = start_batch(env.conn, env.audit, o, found, engine="test")
    copy_batch(env.cfg, env.conn, env.arts, env.audit, bid, o, found)  # verifying, beat now
    r = revert_batch(
        env.conn,
        env.arts,
        env.audit,
        batch_id=bid,
        actor=OWNER,
        now=datetime.now(UTC),
        force_live=True,
    )
    assert r.items_removed == 9 and env.items_of(bid) == [] and env.digests() == set()


def test_unknown_import_and_reverting_twice(env: Env) -> None:
    with pytest.raises(NoSuchImport):
        env.revert("0190f000-0000-7000-8000-000000000000")
    s = env.run()
    env.revert(s.batch_id)
    assert env.revert(s.batch_id) == RevertSummary(s.batch_id, 0, 0)
    assert env.batch(s.batch_id)["status"] == "reverted"


def test_batch_state_calls_a_stale_beat_interrupted(env: Env) -> None:
    s = env.run()
    now = datetime.now(UTC)
    for status in ("running", "verifying", "reverting"):
        env.conn.execute("UPDATE import_batch SET status = ? WHERE id = ?", (status, s.batch_id))
        row = env.batch(s.batch_id)
        assert batch_state(row, now) == status
        assert batch_state(row, now + timedelta(seconds=batch.STALE_SECONDS + 1)) == "interrupted"
    for status in ("complete", "reverted"):
        env.conn.execute("UPDATE import_batch SET status = ? WHERE id = ?", (status, s.batch_id))
        assert batch_state(env.batch(s.batch_id), now + timedelta(days=1)) == status


# ----- interrupted imports and reverts -----


def test_fr_14_7_interrupted_batch_is_recovered(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    before = env.capture(text="made before the import")
    bid = _stopped_batch(env, monkeypatch, after=4)
    assert len(env.items_of(bid)) == 4 and len(env.digests()) == 3
    meanwhile = env.capture(text="made while it was stopped")
    assert recover_interrupted(env.conn, env.arts, env.audit, now=datetime.now(UTC)) == []
    env.age_beat(bid)
    assert recover_interrupted(env.conn, env.arts, env.audit, now=datetime.now(UTC)) == [bid]
    assert env.items_of(bid) == [] and env.digests() == set()
    assert sorted(env.visible()) == sorted([before, meanwhile])
    b = env.batch(bid)
    assert b["status"] == "reverted" and b["outcome"].startswith("Stopped before it finished")


def test_a_batch_start_batch_left_part_way_is_recovered(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("made-up failure")

    monkeypatch.setattr(batch, "_entry", fail)
    o = ImportOptions(name="made-up", layer="own", source=env.src, only=ALL)
    with pytest.raises(OSError, match="made-up failure"):
        start_batch(env.conn, env.audit, o, select(walk_source(env.src, env.cfg), ALL), engine="t")
    (bid,) = [r[0] for r in env.conn.execute("SELECT id FROM import_batch")]
    env.age_beat(bid)
    assert recover_interrupted(env.conn, env.arts, env.audit, now=datetime.now(UTC)) == [bid]
    assert env.batch(bid)["status"] == "reverted"


def test_interrupted_revert_finishes_on_rerun(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    s = env.run()
    monkeypatch.setattr(revert, "CHUNK", 3)
    real = revert._remove_chunk
    calls = 0

    def crash_after_one(*args: object, **kwargs: object) -> tuple[int, int]:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RuntimeError("made-up crash")
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(revert, "_remove_chunk", crash_after_one)
    with pytest.raises(RuntimeError, match="made-up crash"):
        env.revert(s.batch_id)
    monkeypatch.setattr(revert, "_remove_chunk", real)
    assert len(env.items_of(s.batch_id)) == s.imported - 3
    assert env.visible() == []  # nothing of a reverting batch shows
    now = datetime.now(UTC)
    later = now + timedelta(minutes=2)
    assert batch_state(env.batch(s.batch_id), now) == "reverting"
    assert batch_state(env.batch(s.batch_id), later) == "interrupted"
    with pytest.raises(ImportRunning):
        env.revert(s.batch_id, now=now)
    r = env.revert(s.batch_id, now=later)
    assert r.items_removed == s.imported - 3
    assert env.items_of(s.batch_id) == [] and env.digests() == set()
    assert env.batch(s.batch_id)["status"] == "reverted"
    assert list((env.arts.root / "tmp").iterdir()) == []


def test_f6_a_file_set_aside_by_a_crashed_chunk_comes_back(env: Env) -> None:
    s = env.run()
    digest = next(iter(env.digests()))
    aside = env.arts.set_aside(digest)  # a chunk that died before its commit
    assert aside is not None and not env.arts.path(digest).exists()
    assert recover_interrupted(env.conn, env.arts, env.audit, now=datetime.now(UTC)) == []
    env.arts.verify(digest)
    assert len(env.visible()) == s.imported


# ----- what is left afterwards -----


def test_revert_leaves_no_paths(env: Env) -> None:
    s = env.run()
    b = env.batch(s.batch_id)
    assert b["report"] is not None
    env.revert(s.batch_id)
    after = env.batch(s.batch_id)
    n = env.conn.execute("SELECT count(*) FROM import_entry WHERE batch_id = ?", (s.batch_id,))
    assert n.fetchone()[0] == 0
    assert after["report"] is None and after["finished_at"].endswith("Z")
    for k in ("found", "imported", "skipped", "failed", "attention", "bytes", "name"):
        assert after[k] == b[k]
    assert after["outcome"] == "Undone on request."


def test_nfr_7_1_revert_is_recorded(env: Env) -> None:
    s = env.run()
    ids = env.items_of(s.batch_id)
    env.revert(s.batch_id)
    store = ItemStore(env.conn, env.arts, recover=False)
    for item_id in ids:
        assert [c["op"] for c in store.changes(item_id)] == ["import.create", "item.retract"]
    rows = env.audit.conn.execute(
        "SELECT * FROM audit WHERE purpose = ? ORDER BY seq", (f"import-revert:{s.batch_id}",)
    ).fetchall()
    assert rows[0]["op"] == "import.revert" and rows[0]["actor"] == "owner"
    assert [r["op"] for r in rows[1:]] == ["item.retract"] * len(ids)
    assert sorted(r["item_id"] for r in rows[1:]) == sorted(ids)
    assert env.audit.verify() is None
    text = " ".join(str(v) for r in rows for v in tuple(r))
    for rel in ("notes", "pics", ".md", ".png", str(env.src)):
        assert rel not in text


def test_reimport_after_revert_brings_everything_back(env: Env) -> None:
    first = env.run()
    env.revert(first.batch_id)
    second = env.run()
    assert (second.imported, second.skipped, second.failed) == (
        first.imported,
        first.skipped,
        first.failed,
    )
    assert len(env.visible()) == first.imported and len(env.digests()) == 5
    for d in env.digests():
        env.arts.verify(d)


# ----- stray files -----


def _old(path: Path, hours: int = 2) -> None:
    t = (datetime.now(UTC) - timedelta(hours=hours)).timestamp()
    os.utime(path, (t, t))


def _put(arts: ArtifactStore, data: bytes) -> str:
    with arts.writer(max_bytes=1024) as w:
        w.write(data)
    return w.digest


def test_sweep_spares_young_and_referenced_files(env: Env) -> None:
    old_orphan = _put(env.arts, b"made-up orphan, old")
    young_orphan = _put(env.arts, b"made-up orphan, young")
    reused = _put(env.arts, b"made-up orphan a capture is reusing")
    photo = Installation(env.cfg, env.tmp, env.tmp).capture(data=PNG)
    assert photo.artifact_digest is not None
    for d in (old_orphan, reused, photo.artifact_digest):
        _old(env.arts.path(d))
    assert _put(env.arts, b"made-up orphan a capture is reusing") == reused  # fresh mtime
    tmp = env.arts.root / "tmp"
    leftover, young_tmp = tmp / "tmpmadeup1", tmp / "tmpmadeup2"
    aside = tmp / f"{photo.artifact_digest}.made-up.retracting"
    for p in (leftover, young_tmp, aside):
        p.write_bytes(b"made-up")
    _old(leftover)
    _old(aside)

    n = sweep_unreferenced(env.conn, env.arts, older_than=timedelta(hours=1), now=datetime.now(UTC))
    assert n == 2
    assert env.digests() == {young_orphan, reused, photo.artifact_digest}
    assert sorted(p.name for p in tmp.iterdir()) == sorted([young_tmp.name, aside.name])


def test_task_3_a_stopped_file_leaves_nothing_after_an_hour(env: Env) -> None:
    stray = _put(env.arts, b"made-up file written before its rows, then a crash")
    now = datetime.now(UTC)
    recover_interrupted(env.conn, env.arts, env.audit, now=now)
    assert env.digests() == {stray}  # young: perhaps a capture still on its way
    recover_interrupted(env.conn, env.arts, env.audit, now=now + timedelta(hours=2))
    assert env.digests() == set()


def test_f7_api_start_sweeps_both_stores(env: Env) -> None:
    locked = ArtifactStore(artifact_root(env.cfg, Store.LOCKED))
    strays = [_put(env.arts, b"made-up stray"), _put(locked, b"made-up locked stray")]
    _old(env.arts.path(strays[0]))
    _old(locked.path(strays[1]))
    start_stores(env.cfg)
    assert env.digests() == set() and list(locked.digests()) == []


def test_f7_a_file_touched_just_before_the_sweep_takes_it_stays(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    reused = _put(env.arts, b"made-up orphan, reused at the last moment")
    _old(env.arts.path(reused))
    real = ArtifactStore.set_aside

    def touched_first(self: ArtifactStore, digest: str) -> Path | None:
        os.utime(self.path(digest))  # a writer reusing it, between the check and the move
        return real(self, digest)

    monkeypatch.setattr(ArtifactStore, "set_aside", touched_first)
    n = sweep_unreferenced(env.conn, env.arts, older_than=timedelta(hours=1), now=datetime.now(UTC))
    assert n == 0
    env.arts.verify(reused)
    assert list((env.arts.root / "tmp").iterdir()) == []
