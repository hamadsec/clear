"""run_import end to end: complete only when accounted and verified; reverted otherwise."""

import errno
import json
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from clear.artifacts import ArtifactStore, ArtifactWriter
from clear.config import Config
from clear.db import open_db
from clear.imports import run as run_module
from clear.imports import verify as verify_module
from clear.imports.batch import DUPLICATE_REMOVED, ImportOptions, copy_batch
from clear.imports.run import ImportFailed, ImportRefused, run_import
from clear.imports.source import Group
from clear.imports.verify import GONE_BEFORE_SAMPLE
from clear.items import ItemStore
from clear.layers import Actor
from clear.runs import last_run
from clear.stores import Store, artifact_root, db_path
from tests.unit.backup_helpers import Installation, build
from tests.unit.import_helpers import ALL, PNG, fake_mounts, make, make_corpus


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    c = replace(Config(), data_root=tmp_path / "data", timezone="Europe/Helsinki")
    build(c)
    return c


@pytest.fixture
def src(tmp_path: Path) -> Path:
    return make_corpus(tmp_path / "source")


@pytest.fixture
def mounts(tmp_path: Path, src: Path) -> Path:
    return fake_mounts(tmp_path / "proc", src)


@pytest.fixture
def reports(tmp_path: Path) -> Path:
    d = tmp_path / "reports"
    d.mkdir()
    return d


def opts(source: Path, only: frozenset[Group] = ALL) -> ImportOptions:
    return ImportOptions(name="made-up batch", layer="external", source=source, only=only)


def holdings(cfg: Config) -> sqlite3.Connection:
    return open_db(db_path(cfg, Store.HOLDINGS))


def list_visible(cfg: Config) -> list[str]:
    conn = holdings(cfg)
    try:
        store = ItemStore(conn, ArtifactStore(artifact_root(cfg, Store.HOLDINGS)), recover=False)
        return [i.id for i in store.list(before=None, limit=1000)]
    finally:
        conn.close()


def batch_row(cfg: Config, bid: str) -> sqlite3.Row:
    conn = holdings(cfg)
    try:
        row: sqlite3.Row | None = conn.execute(
            "SELECT * FROM import_batch WHERE id = ?", (bid,)
        ).fetchone()
        assert row is not None
        return row
    finally:
        conn.close()


def only_file(folder: Path) -> Path:
    files = list(folder.iterdir())
    assert len(files) == 1, files
    return files[0]


def after_copy(monkeypatch: pytest.MonkeyPatch, then: Callable[..., None]) -> None:
    """Run `then(cfg, conn, artifacts, batch_id)` right after the real copy, before verify."""

    def copy_then(*args: Any, **kwargs: Any) -> None:
        copy_batch(*args, **kwargs)
        cfg, conn, artifacts, _audit, bid = args[:5]
        then(cfg, conn, artifacts, bid)

    monkeypatch.setattr(run_module, "copy_batch", copy_then)


def test_fr_14_6_and_14_7_completes_only_when_accounted_and_verified(
    cfg: Config, src: Path, mounts: Path, reports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[int] = []

    def nothing_visible_yet(cfg: Config, conn: sqlite3.Connection, a: object, b: str) -> None:
        seen.append(len(list_visible(cfg)))

    after_copy(monkeypatch, nothing_visible_yet)
    s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
    assert seen == [0]
    assert s.status == "complete" and s.found == s.imported + s.skipped + s.failed == 11
    assert s.outcome == "Completed and verified."
    assert len(list_visible(cfg)) == s.imported == 9
    b = batch_row(cfg, s.batch_id)
    assert b["status"] == "complete" and b["finished_at"].endswith("Z")
    assert (b["found"], b["imported"], b["skipped"], b["failed"]) == (11, 9, 2, 0)


def test_import_complete_is_audited(cfg: Config, src: Path, mounts: Path, reports: Path) -> None:
    s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
    audit = open_db(db_path(cfg, Store.AUDIT), readonly=True)
    try:
        rows = audit.execute("SELECT * FROM audit WHERE op = 'import.complete'").fetchall()
        assert len(rows) == 1
        assert rows[0]["actor"] == "owner" and rows[0]["purpose"] == f"import:{s.batch_id}"
    finally:
        audit.close()


def test_fr_14_5_sample_is_read_back_and_recorded(
    cfg: Config, src: Path, mounts: Path, reports: Path
) -> None:
    s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
    assert s.sample_size == min(s.imported, 100) == 9 and s.sample_mismatches == 0
    b = batch_row(cfg, s.batch_id)
    assert b["sample_size"] == 9 and b["sample_mismatches"] == 0
    assert isinstance(b["sample_seed"], int) and 0 <= b["sample_seed"] < 2**31


def test_file_added_during_import_is_accounted_for(
    cfg: Config, src: Path, mounts: Path, reports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    after_copy(monkeypatch, lambda *_: make(src / "pics/late.png", PNG + b" late"))
    s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
    assert s.status == "complete" and s.found == 12 and s.skipped == 3
    assert s.found == s.imported + s.skipped + s.failed
    conn = holdings(cfg)
    try:
        e = conn.execute(
            "SELECT * FROM import_entry WHERE batch_id = ? AND rel_path = 'pics/late.png'",
            (s.batch_id,),
        ).fetchone()
    finally:
        conn.close()
    assert e["outcome"] == "skipped" and e["reason"].startswith("appeared during the import")


def test_fr_14_10_report_has_every_section_and_reconciles(
    cfg: Config, src: Path, mounts: Path, reports: Path
) -> None:
    s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
    path = only_file(reports)
    assert path.name.endswith(f"-{s.batch_id}.md")
    assert len(path.name.split("-", 1)[0]) == len("20261213T120000Z")
    r = path.read_text(encoding="utf-8")
    for heading in (
        "What came in",
        "What did not come in",
        "Needs attention",
        "What the checks found",
        "How to undo it",
    ):
        assert heading in r
    assert "Every file is accounted for" in r
    assert batch_row(cfg, s.batch_id)["report"] == r
    assert str(path) in s.report_where


def test_d3_a_batch_of_some_groups_reconciles_against_the_whole_folder(
    cfg: Config, src: Path, mounts: Path, reports: Path
) -> None:
    a = run_import(cfg, opts(src, frozenset({"notes"})), reports_dir=reports, mounts_file=mounts)
    b = run_import(cfg, opts(src, ALL - {"notes"}), reports_dir=None, mounts_file=mounts)
    for s in (a, b):
        assert s.status == "complete" and s.found == 11
        assert s.found == s.imported + s.skipped + s.failed
    assert a.imported == 2 and b.imported == 7
    assert len(list_visible(cfg)) == 9


def test_source_must_be_read_only(cfg: Config, src: Path, tmp_path: Path) -> None:
    rw = fake_mounts(tmp_path / "proc-rw", src, options="rw,relatime")
    with pytest.raises(ImportRefused, match=r"must be shared read-only .*:/source:ro"):
        run_import(cfg, opts(src), reports_dir=None, mounts_file=rw)
    not_a_mount = fake_mounts(tmp_path / "proc-other", tmp_path / "elsewhere")
    with pytest.raises(ImportRefused, match="read-only"):
        run_import(cfg, opts(src), reports_dir=None, mounts_file=not_a_mount)
    conn = holdings(cfg)
    try:
        assert conn.execute("SELECT count(*) FROM import_batch").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM item").fetchone()[0] == 0
    finally:
        conn.close()
    assert list(ArtifactStore(artifact_root(cfg, Store.HOLDINGS)).digests()) == []


def test_another_live_import_is_refused(
    cfg: Config, src: Path, mounts: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse_while_live(cfg: Config, conn: sqlite3.Connection, a: object, b: str) -> None:
        with pytest.raises(ImportRefused, match="Another import is running"):
            run_import(cfg, opts(src), reports_dir=None, mounts_file=mounts)

    after_copy(monkeypatch, refuse_while_live)
    s = run_import(cfg, opts(src), reports_dir=None, mounts_file=mounts)
    assert s.status == "complete"
    conn = holdings(cfg)
    try:
        assert conn.execute("SELECT count(*) FROM import_batch").fetchone()[0] == 1
    finally:
        conn.close()


def test_report_folder_unwritable_is_said_not_fatal(
    cfg: Config, src: Path, mounts: Path, tmp_path: Path
) -> None:
    missing = tmp_path / "no-such-folder"
    s = run_import(cfg, opts(src), reports_dir=missing, mounts_file=mounts)
    assert s.status == "complete"
    assert (
        "kept in Clear only" in s.report_where and f"import report {s.batch_id}" in s.report_where
    )
    assert not missing.exists()
    assert batch_row(cfg, s.batch_id)["report"]
    s2 = run_import(cfg, opts(src), reports_dir=None, mounts_file=mounts)
    assert "kept in Clear only" in s2.report_where


def test_run_is_recorded_without_paths(cfg: Config, src: Path, mounts: Path, reports: Path) -> None:
    s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
    ops = open_db(db_path(cfg, Store.OPS), readonly=True)
    try:
        row = last_run(ops, "import", "import")
    finally:
        ops.close()
    assert row is not None and row["result"] == "ok"
    detail = json.loads(row["detail"])
    assert detail == {
        "batch_id": s.batch_id,
        "found": 11,
        "imported": 9,
        "skipped": 2,
        "failed": 0,
        "attention": s.attention,
    }
    for rel in ("notes", "pics", "docs", ".csv", ".md", str(src)):
        assert rel not in row["detail"]


# ----- the revert path -----


def _damage_one(cfg: Config, conn: sqlite3.Connection, arts: ArtifactStore, bid: str) -> None:
    digest = conn.execute(
        "SELECT digest FROM import_entry WHERE batch_id = ? AND rel_path = 'docs/r.pdf'", (bid,)
    ).fetchone()[0]
    arts.path(digest).write_bytes(b"%PDF-1.4 damaged")


def batch_id_of_only_batch(cfg: Config) -> str:
    conn = holdings(cfg)
    try:
        rows = conn.execute("SELECT id FROM import_batch").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    return str(rows[0][0])


def _no_trace_of(cfg: Config, bid: str, artifacts_before: set[str]) -> None:
    conn = holdings(cfg)
    try:
        n = conn.execute("SELECT count(*) FROM item WHERE import_batch_id = ?", (bid,))
        assert n.fetchone()[0] == 0
        rows = conn.execute("SELECT count(*) FROM import_entry WHERE batch_id = ?", (bid,))
        assert rows.fetchone()[0] == 0
    finally:
        conn.close()
    assert set(ArtifactStore(artifact_root(cfg, Store.HOLDINGS)).digests()) == artifacts_before
    assert list_visible(cfg) == []


def test_fr_14_4_damaged_artifact_reverts_the_batch(
    cfg: Config, src: Path, mounts: Path, reports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    after_copy(monkeypatch, _damage_one)
    s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
    assert s.status == "reverted" and "digest" in s.outcome
    b = batch_row(cfg, s.batch_id)
    assert b["status"] == "reverted" and "digest" in b["outcome"] and b["report"] is None
    _no_trace_of(cfg, s.batch_id, set())
    assert "Reverted: " in only_file(reports).read_text(encoding="utf-8")


def test_fr_14_5_mismatch_on_unchanged_source_reverts(
    cfg: Config, src: Path, mounts: Path, reports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def alter_keeping_size_and_time(*_: object) -> None:
        path = src / "data.csv"
        st = path.stat()
        make(path, b"a,b\n9,9\n", mtime_ns=st.st_mtime_ns)

    after_copy(monkeypatch, alter_keeping_size_and_time)
    s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
    assert s.status == "reverted" and s.sample_mismatches == 1 and "sample" in s.outcome


def test_review_focus_4_disk_full_mid_copy_reverts(
    cfg: Config, src: Path, mounts: Path, reports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Full(ArtifactWriter):
        def write(self, chunk: bytes) -> None:
            raise OSError(errno.ENOSPC, "No space left on device", str(src / "pics"))

    real = ArtifactStore.writer
    calls = 0

    def writer(self: ArtifactStore, *, max_bytes: int) -> ArtifactWriter:
        nonlocal calls
        calls += 1
        return Full(self, max_bytes=max_bytes) if calls == 3 else real(self, max_bytes=max_bytes)

    monkeypatch.setattr(ArtifactStore, "writer", writer)
    with pytest.raises(ImportFailed, match="ENOSPC") as raised:
        run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
    assert str(src) not in str(raised.value)
    assert "Reverted: " in only_file(reports).read_text(encoding="utf-8")
    _no_trace_of(cfg, batch_id_of_only_batch(cfg), set())


def test_a_reverted_run_is_recorded_without_paths(
    cfg: Config, src: Path, mounts: Path, reports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    after_copy(monkeypatch, _damage_one)
    s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
    ops = open_db(db_path(cfg, Store.OPS), readonly=True)
    try:
        row = last_run(ops, "import", "import")
    finally:
        ops.close()
    assert row is not None and row["result"] == "failed"
    assert json.loads(row["detail"])["batch_id"] == s.batch_id
    for rel in ("notes", "pics", "docs", ".pdf", str(src)):
        assert rel not in row["detail"]


def test_a_failed_verify_never_makes_anything_visible(
    cfg: Config, src: Path, mounts: Path, reports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether or not the revert itself finishes, nothing of the batch is ever visible."""
    after_copy(monkeypatch, _damage_one)
    try:
        s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
        assert s.status == "reverted"
    except ImportFailed as e:  # the revert could not finish: left for the next run
        assert "digest" in str(e) and str(src) not in str(e)
    assert list_visible(cfg) == []
    conn = holdings(cfg)
    try:
        b = conn.execute("SELECT * FROM import_batch").fetchone()
    finally:
        conn.close()
    assert b["status"] != "complete" and "digest" in b["outcome"] and b["report"] is None
    assert "Reverted: " in only_file(reports).read_text(encoding="utf-8")


def _after_reconcile(monkeypatch: pytest.MonkeyPatch, then: Callable[[], None]) -> None:
    real = verify_module._Verify.reconcile

    def reconcile_then(self: verify_module._Verify) -> None:
        real(self)
        then()

    monkeypatch.setattr(verify_module._Verify, "reconcile", reconcile_then)


def test_fr_14_5_one_sampled_file_gone_still_completes_and_says_so(
    cfg: Config, src: Path, mounts: Path, reports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _after_reconcile(monkeypatch, lambda: (src / "data.csv").unlink())
    s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
    assert s.status == "complete" and s.sample_size == 8
    assert batch_row(cfg, s.batch_id)["sample_size"] == 8
    r = only_file(reports).read_text(encoding="utf-8")
    assert "Sample: 8 of 9 items picked were read back and compared" in r
    assert f"### {GONE_BEFORE_SAMPLE} (1)\n\n- data.csv\n" in r


def test_fr_14_5_a_folder_gone_before_the_sample_is_never_completed(
    cfg: Config, src: Path, mounts: Path, reports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether or not the revert itself finishes, nothing is visible and the outcome names
    the sample check."""
    _after_reconcile(monkeypatch, lambda: shutil.rmtree(src))
    try:
        s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
        assert s.status == "reverted" and "sample check" in s.outcome
    except ImportFailed as e:
        assert "sample check" in str(e) and str(src) not in str(e)
    assert list_visible(cfg) == []
    b = batch_row(cfg, batch_id_of_only_batch(cfg))
    assert b["status"] != "complete" and b["outcome"].startswith("the sample check failed")
    assert b["sample_size"] == 0


def test_fr_14_5_a_folder_gone_before_the_sample_reverts(
    cfg: Config, src: Path, mounts: Path, reports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _after_reconcile(monkeypatch, lambda: shutil.rmtree(src))
    s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
    assert s.status == "reverted" and s.outcome.startswith("the sample check failed")
    _no_trace_of(cfg, s.batch_id, set())


def test_a_duplicate_of_a_capture_retracted_meanwhile_fails_and_a_rerun_brings_it_in(
    cfg: Config,
    src: Path,
    mounts: Path,
    reports: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Both pictures with PNG's bytes are skipped as the same content as this capture. The
    # owner retracts the capture before the batch completes: they must not end up in no item.
    capture_id = Installation(cfg, tmp_path, tmp_path).capture(data=PNG).id

    def retract_the_capture(cfg: Config, conn: sqlite3.Connection, a: object, b: str) -> None:
        other = holdings(cfg)
        try:
            store = ItemStore(other, ArtifactStore(artifact_root(cfg, Store.HOLDINGS)))
            assert store.retract(capture_id, Actor("owner", "owner")) is True
        finally:
            other.close()

    after_copy(monkeypatch, retract_the_capture)
    s = run_import(cfg, opts(src), reports_dir=reports, mounts_file=mounts)
    assert s.status == "complete"
    assert (s.found, s.imported, s.skipped, s.failed) == (11, 8, 1, 2)
    conn = holdings(cfg)
    try:
        rows = conn.execute(
            "SELECT rel_path, outcome, reason, same_as_item FROM import_entry "
            "WHERE batch_id = ? AND rel_path IN ('pics/p.png', 'pics/copy.png')",
            (s.batch_id,),
        ).fetchall()
    finally:
        conn.close()
    assert [(r["outcome"], r["reason"], r["same_as_item"]) for r in rows] == [
        ("failed", DUPLICATE_REMOVED, None)
    ] * 2
    assert DUPLICATE_REMOVED in only_file(reports).read_text(encoding="utf-8")

    monkeypatch.setattr(run_module, "copy_batch", copy_batch)
    again = run_import(cfg, opts(src), reports_dir=None, mounts_file=mounts)
    assert again.status == "complete" and again.imported == 1  # p.png; copy.png is its double
