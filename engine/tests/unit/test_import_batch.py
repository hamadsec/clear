"""Writing a batch: files copied in pending, kept once, revisions, links, failures, space."""

import errno
import io
import os
import re
import sqlite3
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import pytest

from clear import imports
from clear.artifacts import ArtifactMissing, ArtifactStore, ArtifactWriter
from clear.audit import AuditLog
from clear.config import Config
from clear.db import open_db
from clear.imports import batch
from clear.imports.batch import (
    GIB,
    BatchNotRunning,
    ImportOptions,
    NotEnoughSpace,
    beat_batch,
    copy_batch,
    require_space,
    start_batch,
)
from clear.imports.source import (
    OVER_TEXT_CAP,
    TEXT_CAP_BYTES,
    Found,
    Group,
    select,
    walk_source,
)
from clear.items import Item, ItemStore
from clear.stores import Store, artifact_root, db_path
from tests.unit.backup_helpers import build

ALL: frozenset[Group] = frozenset({"notes", "documents", "photos", "audio", "other"})
PNG = b"\x89PNG\r\n\x1a\n made-up picture"
B_MTIME_NS = 1767225600_123456000  # 2026-01-01T00:00:00.123456Z

NOTE_A = (
    "---\ntitle: made-up\ndate: 2026-03-01\n---\n"
    "Body ![p](../pics/p.png) and [r](../docs/r.pdf) and [[missing.png]] "
    "and [[another note]] and [e](../empty.txt)\n"
)


def make(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.fixture
def src(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    make(root / "notes/a.md", NOTE_A.encode())
    make(root / "notes/b.md", b"\xef\xbb\xbfHello\r\nWorld\r\n")
    make(root / "notes/c.md", b"---\ndate: soon\n---\nmade-up\n")
    make(root / "pics/p.png", PNG)
    make(root / "pics/copy.png", PNG)
    make(root / "docs/r.pdf", b"%PDF-1.4 made-up")
    make(root / "docs/fake.pdf", b"not really a pdf")
    make(root / "data.csv", b"a,b\n1,2\n")
    make(root / "bad.csv", b"caf\xe9")
    make(root / "page.html", b"<p>made-up</p>")
    make(root / "script.py", b"print('made-up')\n")
    make(root / "readme.txt", "Hyvää päivää\n".encode())
    make(root / "empty.txt", b"")
    os.utime(root / "notes/b.md", ns=(B_MTIME_NS, B_MTIME_NS))
    return root


@dataclass
class Env:
    cfg: Config
    conn: sqlite3.Connection
    arts: ArtifactStore
    audit: AuditLog
    store: ItemStore
    src: Path


@pytest.fixture
def data(tmp_path: Path, src: Path) -> Env:
    cfg = replace(Config(), data_root=tmp_path / "data", timezone="Europe/Helsinki")
    build(cfg)
    conn = open_db(db_path(cfg, Store.HOLDINGS))
    arts = ArtifactStore(artifact_root(cfg, Store.HOLDINGS))
    audit = AuditLog(open_db(db_path(cfg, Store.AUDIT)), "import")
    return Env(cfg, conn, arts, audit, ItemStore(conn, arts, recover=False), src)


Layer = Literal["own", "external"]


def opts(
    source: Path, name: str = "batch-one", only: frozenset[Group] = ALL, layer: Layer = "own"
) -> ImportOptions:
    return ImportOptions(name=name, layer=layer, source=source, only=only)


def run(
    env: Env, name: str = "batch-one", only: frozenset[Group] = ALL, layer: Layer = "own"
) -> str:
    o = opts(env.src, name, only, layer)
    found = select(walk_source(env.src, env.cfg), o.only)
    bid = start_batch(env.conn, env.audit, o, found, engine="test")
    copy_batch(env.cfg, env.conn, env.arts, env.audit, bid, o, found)
    return bid


def complete(env: Env, bid: str) -> None:
    env.conn.execute("UPDATE import_batch SET status = 'complete' WHERE id = ?", (bid,))


def entries(env: Env, bid: str) -> dict[str, sqlite3.Row]:
    rows = env.conn.execute("SELECT * FROM import_entry WHERE batch_id = ?", (bid,))
    return {r["rel_path"]: r for r in rows}


def item_of(env: Env, bid: str, rel: str) -> Item:
    item_id = entries(env, bid)[rel]["item_id"]
    assert item_id is not None, entries(env, bid)[rel]["reason"]
    got = env.store.get(item_id, include_pending=True)
    assert got is not None
    return got


def item_count(env: Env) -> int:
    return int(env.conn.execute("SELECT count(*) FROM item").fetchone()[0])


def links(env: Env, kind: str) -> set[tuple[str, str]]:
    rows = env.conn.execute("SELECT from_item, to_item FROM item_link WHERE kind = ?", (kind,))
    return {(r[0], r[1]) for r in rows}


@dataclass
class Imported:
    env: Env
    bid: str


@pytest.fixture
def imported(data: Env) -> Imported:
    return Imported(data, run(data))


def test_fr_14_2_imported_items_have_the_same_shape_as_captures(imported: Imported) -> None:
    env, b = imported.env, imported.bid
    i = item_of(env, b, "notes/a.md")
    assert (i.form, i.origin, i.layer, i.actor) == ("text", "import", "own", "owner")
    assert i.import_batch_id == b
    assert i.layer_basis == "imported; the owner chose own for the batch"
    assert i.layer_confirmed is False
    assert i.recorded_at.endswith("Z")
    # Pending until the batch is verified: invisible to readers.
    assert env.store.get(i.id) is None
    assert env.store.list(before=None, limit=100) == []
    status = env.conn.execute("SELECT status FROM import_batch WHERE id = ?", (b,)).fetchone()
    assert status[0] == "verifying"


def test_fr_8_1_and_con_6_1_file_bytes_kept_once(imported: Imported) -> None:
    env, b = imported.env, imported.bid
    pic = item_of(env, b, "pics/copy.png")
    assert pic.artifact_digest is not None
    assert env.arts.path(pic.artifact_digest).read_bytes() == PNG
    digests = list(env.arts.digests())
    assert len(digests) == len(set(digests))
    held = {
        r[0]
        for r in env.conn.execute(
            "SELECT artifact_digest FROM original WHERE artifact_digest IS NOT NULL"
        )
    }
    assert set(digests) == held
    note = item_of(env, b, "notes/b.md")
    assert note.text is not None
    assert note.text.encode("utf-8") == (env.src / "notes/b.md").read_bytes()
    assert list((env.arts.root / "tmp").iterdir()) == []


def test_fr_14_9_running_twice_duplicates_nothing(data: Env) -> None:
    first = run(data)
    complete(data, first)
    before = item_count(data)
    second = run(data, "batch-two")
    assert item_count(data) == before
    found = {f.rel_path: f for f in walk_source(data.src, data.cfg)}
    for rel, e in entries(data, second).items():
        if found[rel].kind is None:
            assert e["reason"] == "empty file"
            continue
        assert e["outcome"] == "skipped", rel
        assert e["same_as_item"] is not None, rel
        assert e["reason"].startswith("same content as an item already held ("), rel


def test_fr_2_4_two_copies_in_one_folder_are_one_item(imported: Imported) -> None:
    env, b = imported.env, imported.bid
    e = entries(env, b)
    first = e["pics/copy.png"]
    assert first["outcome"] == "imported"
    assert e["pics/p.png"]["outcome"] == "skipped"
    assert e["pics/p.png"]["same_as_item"] == first["item_id"]
    assert e["pics/p.png"]["reason"] == "same content as an item already held (pics/copy.png)"
    assert e["pics/p.png"]["digest"] == first["digest"]


def test_duplicate_of_a_capture_names_a_capture(data: Env) -> None:
    digest, size = data.arts.put(io.BytesIO(PNG), max_bytes=10**6)
    cap = Item(
        id="0190a000-0000-7000-8000-000000000001",
        form="image",
        layer="own",
        layer_basis="captured by the owner",
        layer_confirmed=False,
        origin="capture",
        actor="owner",
        captured_at="2026-12-01T10:00:00Z",
        recorded_at="2026-12-01T10:00:00Z",
        text=None,
        artifact_digest=digest,
        media_type="image/png",
        byte_size=size,
        client_capture_id=None,
    )
    data.store.insert(cap)
    b = run(data)
    e = entries(data, b)["pics/copy.png"]
    assert e["outcome"] == "skipped"
    assert e["same_as_item"] == cap.id
    assert e["reason"] == "same content as an item already held (a capture)"


def test_fr_2_5_changed_file_becomes_a_revision(data: Env) -> None:
    first = run(data)
    complete(data, first)
    old = item_of(data, first, "notes/b.md")
    make(data.src / "notes/b.md", b"Hello again\n")
    second = run(data, "batch-two")
    new = item_of(data, second, "notes/b.md")
    assert new.id != old.id
    assert (new.id, old.id) in links(data, "revision_of")
    attention = entries(data, second)["notes/b.md"]["attention"]
    assert "changed since import batch-one; kept both" in attention


def test_dr_3_date_from_front_matter_or_mtime(imported: Imported) -> None:
    env, b = imported.env, imported.bid
    e = entries(env, b)
    assert e["notes/a.md"]["when_basis"] == "front matter"
    # 2026-03-01 00:00 in Helsinki (before DST) is 22:00 UTC the day before.
    assert item_of(env, b, "notes/a.md").captured_at == "2026-02-28T22:00:00.000000Z"
    assert e["notes/b.md"]["when_basis"] == "file modified time"
    assert item_of(env, b, "notes/b.md").captured_at == "2026-01-01T00:00:00.123456Z"
    assert e["notes/b.md"]["mtime_ns"] == B_MTIME_NS
    assert e["notes/c.md"]["when_basis"] == "file modified time"
    assert "front matter date is not a date: soon" in e["notes/c.md"]["attention"]
    assert e["data.csv"]["when_basis"] == "file modified time"


def test_attachments_are_linked(imported: Imported) -> None:
    env, b = imported.env, imported.bid
    e = entries(env, b)
    note = e["notes/a.md"]
    assert note["outcome"] == "imported"
    # p.png was skipped as a copy of copy.png: the link goes to the item held.
    assert links(env, "attachment") == {
        (note["item_id"], e["pics/copy.png"]["item_id"]),
        (note["item_id"], e["docs/r.pdf"]["item_id"]),
    }
    assert "link to 'missing.png' not found" in note["attention"]
    assert "link to '../empty.txt', which was not imported" in note["attention"]
    assert "another note" not in note["attention"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads files whatever their mode")
def test_one_bad_file_does_not_stop_the_run(data: Env) -> None:
    bad = data.src / "docs/r.pdf"
    bad.chmod(0)
    try:
        b = run(data)
    finally:
        bad.chmod(stat.S_IRUSR | stat.S_IWUSR)
    e = entries(data, b)
    assert e["docs/r.pdf"]["outcome"] == "failed"
    assert e["docs/r.pdf"]["reason"].startswith("PermissionError: ")
    assert len(e["docs/r.pdf"]["reason"]) <= len("PermissionError: ") + 200
    assert e["docs/fake.pdf"]["outcome"] == "imported"
    assert e["notes/a.md"]["outcome"] == "imported"
    assert "link to '../docs/r.pdf', which was not imported" in e["notes/a.md"]["attention"]


def test_d4_fake_pdf_is_kept_as_a_file(imported: Imported) -> None:
    env, b = imported.env, imported.bid
    i = item_of(env, b, "docs/fake.pdf")
    assert (i.form, i.media_type) == ("file", "application/octet-stream")
    assert i.artifact_digest is not None
    assert env.arts.path(i.artifact_digest).read_bytes() == b"not really a pdf"
    attention = entries(env, b)["docs/fake.pdf"]["attention"]
    assert attention == "the name says .pdf but the content is not a PDF"
    r = item_of(env, b, "docs/r.pdf")
    assert (r.form, r.media_type) == ("document", "application/pdf")


def test_d4_csv_html_py_txt_are_text_originals(imported: Imported) -> None:
    env, b = imported.env, imported.bid
    expected = {
        "data.csv": "text/csv",
        "page.html": "text/html",
        "script.py": "text/x-python",
        "readme.txt": "text/plain",
    }
    for rel, media in expected.items():
        i = item_of(env, b, rel)
        assert i.form == "text", rel
        assert i.media_type.split(";")[0] == media, rel
        assert i.text is not None
        assert i.text.encode("utf-8") == (env.src / rel).read_bytes()


def test_d4_text_that_is_not_utf8_is_kept_as_a_file(imported: Imported) -> None:
    env, b = imported.env, imported.bid
    i = item_of(env, b, "bad.csv")
    assert (i.form, i.media_type) == ("file", "text/csv")
    assert i.artifact_digest is not None
    assert env.arts.path(i.artifact_digest).read_bytes() == b"caf\xe9"
    assert entries(env, b)["bad.csv"]["attention"] == "not UTF-8 text; kept as a file"


def test_f9_text_over_1_mib_is_kept_as_a_file(data: Env) -> None:
    big = b"x" * (TEXT_CAP_BYTES + 1)
    make(data.src / "big.txt", big)
    b = run(data)
    i = item_of(data, b, "big.txt")
    assert (i.form, i.media_type, i.byte_size) == ("file", "text/plain", len(big))
    assert entries(data, b)["big.txt"]["attention"] == OVER_TEXT_CAP


def test_d3_only_the_selected_groups_come_in(data: Env) -> None:
    b = run(data, only=frozenset({"notes"}))
    forms = {r[0] for r in data.conn.execute("SELECT form FROM item")}
    assert forms == {"text"}
    counts = dict(
        data.conn.execute(
            "SELECT outcome, count(*) FROM import_entry WHERE batch_id = ? GROUP BY outcome", (b,)
        ).fetchall()
    )
    not_markdown = [p for p in data.src.rglob("*") if p.is_file() and p.suffix != ".md"]
    assert counts["skipped"] == len(not_markdown)
    e = entries(data, b)
    assert e["pics/p.png"]["reason"] == "not selected for this batch (photos)"


def test_d3_notes_link_to_files_from_the_earlier_batch(data: Env) -> None:
    first = run(data, only=frozenset({"documents", "photos", "other"}), layer="external")
    complete(data, first)
    second = run(data, "batch-two", only=frozenset({"notes"}))
    e1, e2 = entries(data, first), entries(data, second)
    note = e2["notes/a.md"]["item_id"]
    assert links(data, "attachment") == {
        (note, e1["pics/copy.png"]["item_id"]),
        (note, e1["docs/r.pdf"]["item_id"]),
    }
    assert item_of(data, first, "docs/r.pdf").layer == "external"
    assert item_of(data, second, "notes/a.md").layer == "own"


def test_d3_link_to_a_file_not_yet_held_is_an_attention_note(data: Env) -> None:
    b = run(data, only=frozenset({"notes"}))
    e = entries(data, b)["notes/a.md"]
    assert e["outcome"] == "imported"
    assert "link to '../pics/p.png', which is not in this batch and not held yet" in e["attention"]
    assert links(data, "attachment") == set()


def test_links_to_a_pending_batch_do_not_count(data: Env) -> None:
    first = run(data, only=frozenset({"documents", "photos", "other"}))  # left 'verifying'
    second = run(data, "batch-two", only=frozenset({"notes"}))
    assert links(data, "attachment") == set()
    assert entries(data, first)["pics/copy.png"]["outcome"] == "imported"
    assert "not in this batch and not held yet" in entries(data, second)["notes/a.md"]["attention"]


def test_review_focus_4_not_enough_space_refuses_before_writing(
    data: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    @dataclass
    class Fake:
        f_bavail: int = 10
        f_frsize: int = 4096

    seen: list[str] = []

    def fake_statvfs(path: str | Path) -> Fake:
        seen.append(os.fspath(path))
        return Fake()

    monkeypatch.setattr(os, "statvfs", fake_statvfs)
    with pytest.raises(NotEnoughSpace):
        run(data)
    assert seen == [os.fspath(data.cfg.data_root / "holdings")]
    assert item_count(data) == 0
    assert list(data.arts.digests()) == []


def test_require_space_needs_a_fifth_more_and_a_gib() -> None:
    require_space(1200 + GIB, 1000)
    with pytest.raises(NotEnoughSpace):
        require_space(1199 + GIB, 1000)


def test_disk_full_mid_copy_raises(data: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    class Full(ArtifactWriter):
        def write(self, chunk: bytes) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

    real = ArtifactStore.writer
    calls = 0

    def writer(self: ArtifactStore, *, max_bytes: int) -> ArtifactWriter:
        nonlocal calls
        calls += 1
        if calls == 3:
            return Full(self, max_bytes=max_bytes)
        return real(self, max_bytes=max_bytes)

    monkeypatch.setattr(ArtifactStore, "writer", writer)
    o = opts(data.src)
    found = select(walk_source(data.src, data.cfg), o.only)
    bid = start_batch(data.conn, data.audit, o, found, engine="test")
    with pytest.raises(OSError) as raised:
        copy_batch(data.cfg, data.conn, data.arts, data.audit, bid, o, found)
    assert raised.value.errno == errno.ENOSPC
    status = data.conn.execute("SELECT status FROM import_batch WHERE id = ?", (bid,)).fetchone()
    assert status[0] == "running"
    assert list((data.arts.root / "tmp").iterdir()) == []


def test_fr_11_4_import_code_cannot_name_the_locked_store() -> None:
    for p in Path(imports.__file__).parent.glob("*.py"):
        text = p.read_text()
        assert not re.search(r"\blocked\b", text, re.IGNORECASE), p.name


def test_audit_holds_no_paths(imported: Imported) -> None:
    env, b = imported.env, imported.bid
    audit_db = db_path(env.cfg, Store.AUDIT)
    raw = b"".join(
        p.read_bytes() for p in audit_db.parent.iterdir() if p.name.startswith(audit_db.name)
    )
    for rel in entries(env, b):
        assert rel.encode() not in raw, rel
    imported_count = env.conn.execute(
        "SELECT imported FROM import_batch WHERE id = ?", (b,)
    ).fetchone()[0]
    ops = [r["op"] for r in env.audit.conn.execute("SELECT op FROM audit")]
    assert ops.count("import.create") == imported_count
    assert ops.count("import.start") == 1
    assert env.audit.verify() is None


def test_counts_match_entries(imported: Imported) -> None:
    env, b = imported.env, imported.bid
    row = env.conn.execute("SELECT * FROM import_batch WHERE id = ?", (b,)).fetchone()
    counts = dict(
        env.conn.execute(
            "SELECT outcome, count(*) FROM import_entry WHERE batch_id = ? GROUP BY outcome", (b,)
        ).fetchall()
    )
    assert (row["imported"], row["skipped"], row["failed"]) == (
        counts.get("imported", 0),
        counts.get("skipped", 0),
        counts.get("failed", 0),
    )
    assert row["found"] == sum(counts.values()) == len(walk_source(env.src, env.cfg))
    q = "SELECT count(*), coalesce(sum(byte_size), 0) FROM import_entry WHERE batch_id = ? AND "
    attention = env.conn.execute(q + "attention IS NOT NULL", (b,)).fetchone()[0]
    assert row["attention"] == attention
    imported_bytes = env.conn.execute(q + "outcome = 'imported'", (b,)).fetchone()[1]
    assert row["bytes"] == imported_bytes


def test_the_source_is_only_read(data: Env) -> None:
    def snapshot() -> dict[str, tuple[bytes, int]]:
        return {
            str(p.relative_to(data.src)): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in sorted(data.src.rglob("*"))
            if p.is_file()
        }

    before = snapshot()
    run(data)
    assert snapshot() == before


def test_beat_batch_moves_the_beat(imported: Imported) -> None:
    env, b = imported.env, imported.bid
    env.conn.execute("UPDATE import_batch SET beat_at = '2000-01-01T00:00:00Z' WHERE id = ?", (b,))
    assert beat_batch(env.conn, b, status="verifying") is True
    beat = env.conn.execute("SELECT beat_at FROM import_batch WHERE id = ?", (b,)).fetchone()[0]
    assert beat > "2026-"


def test_a_copy_declared_interrupted_writes_nothing_more(
    data: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy that resumes after another run reverted its batch commits nothing more into it."""
    other = open_db(db_path(data.cfg, Store.HOLDINGS))
    real = ArtifactStore.writer
    calls = 0
    at_flip: dict[str, object] = {}

    def batch_rows(bid: str) -> tuple[int, int]:
        items = other.execute("SELECT count(*) FROM item WHERE import_batch_id = ?", (bid,))
        rows = other.execute("SELECT count(*) FROM import_entry WHERE batch_id = ?", (bid,))
        return int(items.fetchone()[0]), int(rows.fetchone()[0])

    def writer(self: ArtifactStore, *, max_bytes: int) -> ArtifactWriter:
        nonlocal calls
        calls += 1
        if calls == 2:  # between two files, another process declares the batch interrupted
            other.execute("UPDATE import_batch SET status = 'reverting' WHERE id = ?", (bid,))
            at_flip["rows"] = batch_rows(bid)
            at_flip["beat"] = other.execute(
                "SELECT beat_at FROM import_batch WHERE id = ?", (bid,)
            ).fetchone()[0]
        return real(self, max_bytes=max_bytes)

    monkeypatch.setattr(ArtifactStore, "writer", writer)
    monkeypatch.setattr(batch, "BEAT_SECONDS", 0)  # beat at every chance
    o = opts(data.src)
    found = select(walk_source(data.src, data.cfg), o.only)
    bid = start_batch(data.conn, data.audit, o, found, engine="test")
    with pytest.raises(BatchNotRunning):
        copy_batch(data.cfg, data.conn, data.arts, data.audit, bid, o, found)
    assert at_flip["rows"][0] > 0  # type: ignore[index]
    assert batch_rows(bid) == at_flip["rows"]
    row = other.execute("SELECT status, beat_at FROM import_batch WHERE id = ?", (bid,)).fetchone()
    assert (row[0], row[1]) == ("reverting", at_flip["beat"])
    assert beat_batch(data.conn, bid) is False
    beat = other.execute("SELECT beat_at FROM import_batch WHERE id = ?", (bid,)).fetchone()[0]
    assert beat == at_flip["beat"]


def test_beat_batch_beats_only_a_batch_with_the_given_status(imported: Imported) -> None:
    env, b = imported.env, imported.bid  # 'verifying' after the copy
    assert beat_batch(env.conn, b) is False
    assert beat_batch(env.conn, b, status="verifying") is True


def test_a_retried_file_repeats_its_audit_line_with_one_item_id(
    data: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = batch._Copy._create
    failed: list[str] = []

    def fail_once(self: batch._Copy, f: Found, *args: Any) -> None:
        if f.rel_path == "data.csv" and not failed:
            failed.append(f.rel_path)
            raise ArtifactMissing("made-up: gone meanwhile")
        real(self, f, *args)

    monkeypatch.setattr(batch._Copy, "_create", fail_once)
    b = run(data)
    assert failed == ["data.csv"]
    item_id = entries(data, b)["data.csv"]["item_id"]
    digest = entries(data, b)["data.csv"]["digest"]
    lines = data.audit.conn.execute(
        "SELECT item_id FROM audit WHERE op = 'import.create' AND digest = ?", (digest,)
    ).fetchall()
    assert [r[0] for r in lines] == [item_id, item_id]
