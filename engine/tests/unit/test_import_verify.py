"""Verifying a written batch against its folder, and the report's text."""

import os
import re
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.config import Config
from clear.db import open_db
from clear.imports import verify
from clear.imports.batch import BatchNotRunning, ImportOptions, copy_batch, start_batch
from clear.imports.report import render_report
from clear.imports.source import Group, select, walk_source
from clear.imports.verify import APPEARED, CHANGED, GONE_BEFORE_SAMPLE, REMOVED, verify_batch
from clear.stores import Store, artifact_root, db_path
from tests.unit.backup_helpers import build
from tests.unit.import_helpers import ALL, make, make_corpus


@dataclass
class Env:
    cfg: Config
    conn: sqlite3.Connection
    arts: ArtifactStore
    audit: AuditLog
    src: Path

    def written(self, only: frozenset[Group] = ALL) -> str:
        """A batch copied in and left 'verifying', as copy_batch leaves it."""
        o = ImportOptions(name="made-up batch", layer="own", source=self.src, only=only)
        found = select(walk_source(self.src, self.cfg), o.only)
        bid = start_batch(self.conn, self.audit, o, found, engine="test")
        copy_batch(self.cfg, self.conn, self.arts, self.audit, bid, o, found)
        return bid

    def entry(self, bid: str, rel: str) -> sqlite3.Row:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM import_entry WHERE batch_id = ? AND rel_path = ?", (bid, rel)
        ).fetchone()
        assert row is not None, rel
        return row

    def batch(self, bid: str) -> sqlite3.Row:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM import_batch WHERE id = ?", (bid,)
        ).fetchone()
        assert row is not None
        return row

    def digest_of(self, bid: str, rel: str) -> str:
        return str(self.entry(bid, rel)["digest"])


@pytest.fixture
def env(tmp_path: Path) -> Env:
    cfg = replace(Config(), data_root=tmp_path / "data", timezone="Europe/Helsinki")
    build(cfg)
    conn = open_db(db_path(cfg, Store.HOLDINGS))
    arts = ArtifactStore(artifact_root(cfg, Store.HOLDINGS))
    audit = AuditLog(open_db(db_path(cfg, Store.AUDIT)), "import")
    return Env(cfg, conn, arts, audit, make_corpus(tmp_path / "source"))


def test_a_clean_batch_has_no_problems(env: Env) -> None:
    bid = env.written()
    v = verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    assert v.problems == []
    b = env.batch(bid)
    assert v.sample_size == b["imported"] > 0 and v.sample_mismatches == 0 and v.sample_seed == 7
    assert b["found"] == b["imported"] + b["skipped"] + b["failed"] == 11
    assert b["status"] == "verifying"


def test_fr_14_5_sample_is_at_most_the_configured_size(env: Env) -> None:
    env.cfg = replace(env.cfg, import_sample_size=2)
    bid = env.written()
    v = verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=1)
    assert v.problems == [] and v.sample_size == 2


def test_fr_14_4_damaged_artifact_is_a_problem(env: Env) -> None:
    bid = env.written()
    env.arts.path(env.digest_of(bid, "docs/r.pdf")).write_bytes(b"%PDF-1.4 damaged")
    v = verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    assert len(v.problems) >= 1 and "digest" in v.problems[0]
    assert "does not match its digest" in env.entry(bid, "docs/r.pdf")["attention"]
    assert not any("docs/r.pdf" in p for p in v.problems)  # problems never name a path


def test_fr_14_4_missing_artifact_is_a_problem(env: Env) -> None:
    bid = env.written()
    env.arts.path(env.digest_of(bid, "pics/q.png")).unlink()
    v = verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    assert any("digest" in p for p in v.problems)
    assert "missing" in env.entry(bid, "pics/q.png")["attention"]


def test_a_note_whose_text_does_not_match_its_digest_is_a_problem(env: Env) -> None:
    bid = env.written()
    # Originals cannot be edited (DR-1); a wrong recorded digest makes the same mismatch.
    env.conn.execute(
        "UPDATE import_entry SET digest = ? WHERE batch_id = ? AND rel_path = 'notes/b.md'",
        ("0" * 64, bid),
    )
    v = verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    assert any("note" in p for p in v.problems)


def test_fr_14_5_mismatch_on_an_unchanged_source_is_a_problem(env: Env) -> None:
    bid = env.written()
    path = env.src / "data.csv"
    st = path.stat()
    path.write_bytes(b"a,b\n9,9\n")  # same size, then the same modified time
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    v = verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    assert v.sample_mismatches == 1
    assert any("sample" in p for p in v.problems)


def test_fr_14_5_mismatch_on_a_changed_source_is_an_attention_note(env: Env) -> None:
    bid = env.written()
    make(env.src / "data.csv", b"a,b\n1,2\n3,4\n", mtime_ns=1767225601_000000000)
    v = verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    assert v.problems == [] and v.sample_mismatches == 0
    assert CHANGED in env.entry(bid, "data.csv")["attention"]


def test_fr_14_3_a_file_that_appeared_is_accounted_for(env: Env) -> None:
    bid = env.written()
    before = env.batch(bid)
    make(env.src / "notes/new.md", b"made-up late note\n")
    v = verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    assert v.problems == []
    e = env.entry(bid, "notes/new.md")
    assert e["outcome"] == "skipped" and e["reason"] == APPEARED
    after = env.batch(bid)
    assert after["found"] == before["found"] + 1 and after["skipped"] == before["skipped"] + 1


def test_a_file_removed_during_the_import_gets_a_note(env: Env) -> None:
    bid = env.written()
    attention = env.batch(bid)["attention"]
    (env.src / "readme.txt").unlink()
    (env.src / "empty.txt").unlink()
    v = verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    assert v.problems == []
    assert REMOVED in env.entry(bid, "readme.txt")["attention"]
    assert REMOVED in env.entry(bid, "empty.txt")["attention"]
    assert env.batch(bid)["attention"] == attention + 2


def test_counts_that_do_not_reconcile_are_a_problem(env: Env) -> None:
    bid = env.written()
    env.conn.execute("UPDATE import_batch SET found = found + 1 WHERE id = ?", (bid,))
    v = verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    assert v.problems and "count" in v.problems[0]


def test_verify_stops_if_the_batch_is_taken_from_under_it(env: Env) -> None:
    bid = env.written()
    env.conn.execute("UPDATE import_batch SET status = 'reverting' WHERE id = ?", (bid,))
    make(env.src / "late.txt", b"made-up")
    with pytest.raises(BatchNotRunning):
        verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    rows = env.conn.execute(
        "SELECT 1 FROM import_entry WHERE batch_id = ? AND rel_path = 'late.txt'", (bid,)
    ).fetchall()
    assert rows == []


def test_verify_beats_as_verifying(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    bid = env.written()
    env.conn.execute(
        "UPDATE import_batch SET beat_at = '2026-01-01T00:00:00.000000Z' WHERE id = ?", (bid,)
    )
    monkeypatch.setattr("clear.imports.verify.BEAT_SECONDS", 0)
    verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    assert env.batch(bid)["beat_at"] > "2026-12-01"


def test_the_source_is_only_read(env: Env) -> None:
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in env.src.rglob("*") if p.is_file()}
    bid = env.written()
    verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    after = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in env.src.rglob("*") if p.is_file()}
    assert after == before


# ----- the report -----


def _complete(env: Env, bid: str) -> None:
    env.conn.execute(
        "UPDATE import_batch SET status = 'complete', finished_at = started_at, "
        "sample_size = 3, sample_mismatches = 0, sample_seed = 7, "
        "outcome = 'Completed and verified.' WHERE id = ?",
        (bid,),
    )


def test_fr_14_10_report_sections_in_order(env: Env) -> None:
    bid = env.written()
    verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    _complete(env, bid)
    r = render_report(env.conn, bid, tz="Europe/Helsinki")
    headings = [
        "Completed and verified",
        "Found 11 files: 9 imported, 2 skipped, 0 failed. Every file is accounted for.",
        "## What came in",
        "## What did not come in",
        "## Needs attention",
        "## What the checks found",
        "## How to undo it",
    ]
    places = [r.index(h) for h in headings]
    assert places == sorted(places)
    assert "Layer: own" in r
    assert "5 of 5 stored files match their digests" in r
    assert "Sample: 3 items read back and compared with the folder, 0 differences" in r
    assert f"import revert {bid}" in r
    assert "### not UTF-8 text; kept as a file (1)\n\n- bad.csv\n" in r  # a note is never split
    assert "- pics/p.png (same as pics/copy.png)" in r
    assert "captures made since" in r


def test_report_groups_what_did_not_come_in(env: Env) -> None:
    bid = env.written(only=frozenset({"notes", "other"}))
    verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    _complete(env, bid)
    r = render_report(env.conn, bid, tz="Europe/Helsinki")
    section = r[r.index("## What did not come in") : r.index("## Needs attention")]
    # Not selected: one count per group, and no paths.
    assert re.search(r"photos: 3 files", section)
    assert re.search(r"documents: 1 file\b", section)
    assert "pics/p.png" not in section and "docs/r.pdf" not in section
    assert "empty file (1)" in section and "empty.txt" in section
    assert "Took notes, other" in r and "left audio, documents, photos" in r


def test_report_counts_dates_and_kinds(env: Env) -> None:
    bid = env.written()
    verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    _complete(env, bid)
    r = render_report(env.conn, bid, tz="Europe/Helsinki")
    came = r[r.index("## What came in") : r.index("## What did not come in")]
    assert "2 notes" in came and "2 pictures" in came and "1 document" in came
    assert "1 audio file" in came and "2 text files" in came and "1 other file" in came
    assert "1 date from front matter, 8 from file modified times" in came


def test_report_dates_are_in_the_install_timezone(env: Env) -> None:
    bid = env.written()
    env.conn.execute(
        "UPDATE import_batch SET started_at = '2026-06-01T09:30:00.000000Z' WHERE id = ?", (bid,)
    )
    _complete(env, bid)
    r = render_report(env.conn, bid, tz="Europe/Helsinki")
    assert "2026-06-01 12:30" in r and "Europe/Helsinki" in r


def test_a_reverted_report_says_why_and_needs_no_undo(env: Env) -> None:
    bid = env.written()
    env.conn.execute(
        "UPDATE import_batch SET outcome = 'the digest check failed' WHERE id = ?", (bid,)
    )
    r = render_report(env.conn, bid, tz="UTC")
    assert r.splitlines()[2].startswith("Reverted: the digest check failed")
    assert "## How to undo it" in r and "Nothing to undo" in r


def _after_reconcile(monkeypatch: pytest.MonkeyPatch, then: Callable[[], None]) -> None:
    real = verify._Verify.reconcile

    def reconcile_then(self: verify._Verify) -> None:
        real(self)
        then()

    monkeypatch.setattr(verify._Verify, "reconcile", reconcile_then)


def test_fr_14_5_a_folder_gone_before_the_sample_fails_the_check(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    bid = env.written()
    _after_reconcile(monkeypatch, lambda: shutil.rmtree(env.src))
    v = verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    assert v.sample_size == 0  # nothing was compared, and nothing is claimed
    assert any(p.startswith("the sample check failed: only 0 of 9") for p in v.problems)
    assert GONE_BEFORE_SAMPLE in env.entry(bid, "data.csv")["attention"]


def test_fr_14_5_one_sampled_file_gone_is_counted_as_not_compared(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    bid = env.written()
    _after_reconcile(monkeypatch, lambda: (env.src / "data.csv").unlink())
    v = verify_batch(env.cfg, env.conn, env.arts, bid, env.src, seed=7)
    assert v.problems == [] and v.sample_size == 8 and v.sample_mismatches == 0
    assert GONE_BEFORE_SAMPLE in env.entry(bid, "data.csv")["attention"]
