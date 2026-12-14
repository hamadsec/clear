"""Writing a batch: copy the selected files of a source folder into Clear, pending.

The batch's items stay pending (hidden from readers) until the batch is verified. Every file's
bytes are on disk (fsynced by the artifact writer) before its row commits, and every file's
rows commit in their own short write transaction, so a phone capture waits at most for one
file's rows. The source folder is only ever read.

Duplicates, links and revisions count only items outside any batch, items of complete batches
and items of this batch: never a batch that is still pending (pre-flight F5).
"""

import errno
import hashlib
import os
import posixpath
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from clear.artifacts import CHUNK, ArtifactMissing, ArtifactStore, TooLarge
from clear.audit import AuditLog
from clear.config import Config
from clear.db import write_tx
from clear.imports.source import (
    OVER_TEXT_CAP,
    TEXT_CAP_BYTES,
    Found,
    Group,
    Kind,
    NotText,
    PathIndex,
    check_content,
    front_matter_date,
    note_links,
    read_note,
)
from clear.items import Item, ItemStore, storable_name
from clear.layers import Form, layer_for_import

BEAT_SECONDS = 10
STALE_SECONDS = 60
GIB = 1024**3
# Skipped entries written per write transaction by start_batch: short enough that a capture
# waiting for the write lock waits milliseconds, not seconds.
ENTRY_CHUNK = 200
# A file whose artifact a concurrent retract took between store and commit is tried again.
ATTEMPTS = 3
ACTOR = "owner"

NOT_SELECTED = "not selected for this batch"
NOT_UTF8 = "not UTF-8 text; kept as a file"
GREW = "grew past [import] max_file_mb during the import"
# A skipped file's reason starts with this when an item already holds its bytes.
SAME_CONTENT = "same content as an item already held"
# Such a file's reason once that item was removed before the batch completed (run._complete).
DUPLICATE_REMOVED = (
    "the item with the same content was removed during the import; "
    "run the import again to bring this file in"
)
_NOTE_SUFFIXES = (".md", ".markdown")
_STOP_ERRNOS = (errno.ENOSPC, errno.EDQUOT)

_FORMS: dict[Kind, Form] = {
    "note": "text",
    "text": "text",
    "document": "document",
    "image": "image",
    "audio": "audio",
    "file": "file",
}


@dataclass(frozen=True)
class ImportOptions:
    name: str
    layer: Literal["own", "external"]
    source: Path
    only: frozenset[Group]


class NotEnoughSpace(Exception):
    """The free space does not cover the import with a margin; nothing was written."""


class BatchNotRunning(Exception):
    """The batch stopped being 'running' while it was copied (another process took it)."""


class _SourceError(Exception):
    """Reading the source file failed: that file's entry fails and the run goes on."""

    def __init__(self, err: OSError) -> None:
        super().__init__(str(err))
        self.err = err


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _now() -> str:
    return _stamp(datetime.now(UTC))


def _stamp_ns(ns: int) -> str:
    seconds, rest = divmod(ns, 10**9)
    return _stamp(datetime.fromtimestamp(seconds, UTC).replace(microsecond=rest // 1000))


def require_space(free_bytes: int, needed_bytes: int) -> None:
    """Raise NotEnoughSpace unless free >= needed * 1.2 + 1 GiB (integer arithmetic)."""
    if free_bytes * 5 >= needed_bytes * 6 + 5 * GIB:
        return
    want = (needed_bytes * 6 // 5 + GIB) // (1024 * 1024)
    have = free_bytes // (1024 * 1024)
    raise NotEnoughSpace(
        f"Not enough free space for this import: it needs about {want} MB free "
        f"and {have} MB is free. Free some space and run it again."
    )


def beat_batch(conn: sqlite3.Connection, batch_id: str, *, status: str = "running") -> bool:
    """Mark the batch alive now, only while it has `status`; False if it does not.

    Inside the caller's transaction if one is open. A batch another process has declared
    interrupted (reverting, reverted) is never beaten by a copy that resumes late.
    """
    sql = "UPDATE import_batch SET beat_at = ? WHERE id = ? AND status = ?"
    if conn.in_transaction:
        return conn.execute(sql, (_now(), batch_id, status)).rowcount == 1
    with write_tx(conn):
        return conn.execute(sql, (_now(), batch_id, status)).rowcount == 1


def _require_running(conn: sqlite3.Connection, batch_id: str) -> None:
    """Under the write lock: stop unless the batch is still 'running'.

    A revert takes the same lock, so a copy that resumes after its batch was declared
    interrupted commits nothing more into it.
    """
    row = conn.execute("SELECT status FROM import_batch WHERE id = ?", (batch_id,)).fetchone()
    if row is None or row[0] != "running":
        raise BatchNotRunning(f"import {batch_id} is no longer running")


def _entry(
    conn: sqlite3.Connection,
    batch_id: str,
    f: Found,
    *,
    outcome: str,
    reason: str | None,
    attention: str | None,
    item_id: str | None = None,
    same_as: str | None = None,
    digest: str | None = None,
    size: int | None = None,
    when_basis: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO import_entry (batch_id, rel_path, outcome, reason, item_id, same_as_item, "
        "digest, byte_size, mtime_ns, when_basis, attention) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            batch_id,
            storable_name(f.rel_path),
            outcome,
            reason,
            item_id,
            same_as,
            digest,
            f.size if size is None else size,
            f.mtime_ns,
            when_basis,
            attention,
        ),
    )


def _count(
    conn: sqlite3.Connection,
    batch_id: str,
    *,
    imported: int = 0,
    skipped: int = 0,
    failed: int = 0,
    attention: int = 0,
    size: int = 0,
) -> None:
    conn.execute(
        "UPDATE import_batch SET imported = imported + ?, skipped = skipped + ?, "
        "failed = failed + ?, attention = attention + ?, bytes = bytes + ? WHERE id = ?",
        (imported, skipped, failed, attention, size, batch_id),
    )


def _join(notes: list[str]) -> str | None:
    unique = list(dict.fromkeys(n for n in notes if n))
    return "; ".join(unique) or None


def start_batch(
    conn: sqlite3.Connection,
    audit: AuditLog,
    opts: ImportOptions,
    found: list[Found],
    *,
    engine: str,
) -> str:
    """Open a 'running' batch over the whole selected list; files with no kind are skipped."""
    batch_id = str(uuid.uuid7())
    audit.append(actor=ACTOR, purpose=f"import:{batch_id}", op="import.start")
    now = _now()
    with write_tx(conn):
        conn.execute(
            "INSERT INTO import_batch (id, name, layer, status, started_at, beat_at, engine, "
            "found) VALUES (?, ?, ?, 'running', ?, ?, ?, ?)",
            (batch_id, opts.name, opts.layer, now, now, engine, len(found)),
        )
    skipped = [f for f in found if f.kind is None]
    for start in range(0, len(skipped), ENTRY_CHUNK):
        chunk = skipped[start : start + ENTRY_CHUNK]
        with write_tx(conn):
            _require_running(conn, batch_id)
            for f in chunk:
                _entry(conn, batch_id, f, outcome="skipped", reason=f.reason, attention=f.attention)
            flagged = sum(1 for f in chunk if f.attention)
            _count(conn, batch_id, skipped=len(chunk), attention=flagged)
            beat_batch(conn, batch_id)
    return batch_id


@dataclass(frozen=True)
class _Stored:
    form: Form
    media_type: str
    text: str | None
    digest: str
    size: int
    notes: list[str]


@dataclass(frozen=True)
class _Done:
    """What became of a file of this batch, for the notes' links."""

    outcome: str
    item_id: str | None
    same_as: str | None
    reason: str | None


# Items a new file may duplicate or link to: outside any batch, in a complete batch, or here.
_HELD_ARTIFACT = (
    "SELECT i.id FROM original o JOIN item i ON i.id = o.item_id "
    "LEFT JOIN import_batch b ON b.id = i.import_batch_id "
    "WHERE o.artifact_digest = ? "
    "AND (i.import_batch_id IS NULL OR b.status = 'complete' OR b.id = ?) "
    "ORDER BY i.id LIMIT 1"
)
_HELD_ENTRY = (
    "SELECT e.item_id FROM import_entry e JOIN import_batch b ON b.id = e.batch_id "
    "WHERE e.digest = ? AND e.outcome = 'imported' AND e.item_id IS NOT NULL "
    "AND (b.status = 'complete' OR b.id = ?) ORDER BY e.item_id LIMIT 1"
)
_HELD_NAME = (
    "SELECT e.rel_path FROM import_entry e JOIN import_batch b ON b.id = e.batch_id "
    "WHERE e.item_id = ? AND e.outcome = 'imported' AND (b.status = 'complete' OR b.id = ?) "
    "ORDER BY b.started_at LIMIT 1"
)
_EARLIER = (
    "SELECT e.digest, e.item_id, b.name FROM import_entry e "
    "JOIN import_batch b ON b.id = e.batch_id "
    "WHERE e.rel_path = ? AND e.outcome = 'imported' AND b.status = 'complete' AND b.id != ? "
    "ORDER BY b.started_at DESC, b.id DESC LIMIT 1"
)
_EARLIER_TARGET = (
    "SELECT CASE WHEN e.outcome = 'imported' THEN e.item_id ELSE e.same_as_item END AS target "
    "FROM import_entry e JOIN import_batch b ON b.id = e.batch_id "
    "WHERE e.rel_path = ? AND b.status = 'complete' AND b.id != ? "
    "AND (CASE WHEN e.outcome = 'imported' THEN e.item_id ELSE e.same_as_item END) IS NOT NULL "
    "ORDER BY b.started_at DESC, b.id DESC LIMIT 1"
)


class _Copy:
    def __init__(
        self,
        cfg: Config,
        conn: sqlite3.Connection,
        artifacts: ArtifactStore,
        audit: AuditLog,
        batch_id: str,
        opts: ImportOptions,
        found: list[Found],
    ) -> None:
        self.cfg = cfg
        self.conn = conn
        self.artifacts = artifacts
        self.audit = audit
        self.batch_id = batch_id
        self.opts = opts
        self.items = ItemStore(conn, artifacts, recover=False)
        self.index = PathIndex.build(f.rel_path for f in found)
        self.done: dict[str, _Done] = {
            f.rel_path: _Done("skipped", None, None, f.reason) for f in found if f.kind is None
        }
        self.max_bytes = cfg.import_max_file_mb * 1024 * 1024
        self.layer, self.layer_basis = layer_for_import(opts.layer)
        self.last_beat = time.monotonic()

    # ----- the beat -----

    def _beat_if_due(self) -> None:
        """Beat when BEAT_SECONDS have passed: in the open transaction, or in its own."""
        if time.monotonic() - self.last_beat >= BEAT_SECONDS:
            if not beat_batch(self.conn, self.batch_id):
                raise BatchNotRunning(f"import {self.batch_id} is no longer running")
            self.last_beat = time.monotonic()

    # ----- one file -----

    def file(self, f: Found) -> None:
        # One id for every attempt, so a retry repeats the same audit line, not a new item's.
        item_id = str(uuid.uuid7())
        for attempt in range(ATTEMPTS):
            try:
                self._file(f, item_id)
                return
            except ArtifactMissing:
                if attempt == ATTEMPTS - 1:
                    raise

    def _file(self, f: Found, item_id: str) -> None:
        path = self.opts.source / f.rel_path
        notes = [f.attention] if f.attention else []
        try:
            stored = self._store(f, path)
        except _SourceError as e:
            if e.err.errno in _STOP_ERRNOS:
                raise e.err from None
            self._fail(f, f"{type(e.err).__name__}: {str(e.err)[:200]}", notes)
            return
        except TooLarge:
            self._fail(f, GREW, notes)
            return
        notes += stored.notes

        captured = _stamp_ns(f.mtime_ns)
        basis = "file modified time"
        date_note: str | None = None
        if f.kind == "note" and stored.text is not None:
            when = front_matter_date(stored.text, self.cfg.import_date_keys, self.cfg.timezone)
            if when.when is not None:
                captured, basis = _stamp(when.when), "front matter"
            date_note = when.problem

        held = self._held(stored.digest)
        if held is None:
            self.audit.append(
                actor=ACTOR,
                purpose=f"import:{self.batch_id}",
                op="import.create",
                item_id=item_id,
                digest=stored.digest,
            )
        with write_tx(self.conn):
            _require_running(self.conn, self.batch_id)
            held_now = self._held(stored.digest)
            if held_now is not None:
                self._skip_same(f, stored, held_now, notes)
                return
            if held is not None:
                # The item it duplicated went meanwhile, perhaps with its file: start again.
                raise ArtifactMissing("the item this file duplicates was removed meanwhile")
            self._create(f, stored, item_id, captured, basis, notes, date_note)

    def _held(self, digest: str) -> tuple[str, str] | None:
        """The earliest item already holding these bytes, and its rel_path or 'a capture'."""
        ids = [
            r[0]
            for sql in (_HELD_ARTIFACT, _HELD_ENTRY)
            if (r := self.conn.execute(sql, (digest, self.batch_id)).fetchone()) is not None
        ]
        if not ids:
            return None
        item_id = min(ids)
        name = self.conn.execute(_HELD_NAME, (item_id, self.batch_id)).fetchone()
        return item_id, name[0] if name is not None else "a capture"

    def _skip_same(
        self, f: Found, stored: _Stored, held: tuple[str, str], notes: list[str]
    ) -> None:
        same_as, label = held
        attention = _join(notes)
        _entry(
            self.conn,
            self.batch_id,
            f,
            outcome="skipped",
            reason=f"{SAME_CONTENT} ({label})",
            attention=attention,
            same_as=same_as,
            digest=stored.digest,
            size=stored.size,
        )
        _count(self.conn, self.batch_id, skipped=1, attention=int(attention is not None))
        self._beat_if_due()
        self.done[f.rel_path] = _Done("skipped", None, same_as, "same content")

    def _create(
        self,
        f: Found,
        stored: _Stored,
        item_id: str,
        captured: str,
        basis: str,
        notes: list[str],
        date_note: str | None,
    ) -> None:
        revision_of: str | None = None
        earlier = self.conn.execute(_EARLIER, (storable_name(f.rel_path), self.batch_id)).fetchone()
        if earlier is not None and earlier["digest"] != stored.digest:
            notes.append(f"changed since import {earlier['name']}; kept both")
            revision_of = earlier["item_id"]
        if date_note:
            notes.append(date_note)
        targets: list[str] = []
        if f.kind == "note" and stored.text is not None:
            targets, link_notes = self._links(stored.text, f.rel_path)
            notes += link_notes

        self.items.insert_rows(
            Item(
                id=item_id,
                form=stored.form,
                layer=self.layer,
                layer_basis=self.layer_basis,
                layer_confirmed=False,
                origin="import",
                actor=ACTOR,
                captured_at=captured,
                recorded_at=_now(),
                text=stored.text,
                artifact_digest=None if stored.text is not None else stored.digest,
                media_type=stored.media_type,
                byte_size=stored.size,
                client_capture_id=None,
                import_batch_id=self.batch_id,
            ),
            op="import.create",
        )
        if revision_of is not None:
            self.conn.execute(
                "INSERT OR IGNORE INTO item_link (from_item, to_item, kind) "
                "VALUES (?, ?, 'revision_of')",
                (item_id, revision_of),
            )
        for to in targets:
            self.conn.execute(
                "INSERT OR IGNORE INTO item_link (from_item, to_item, kind) "
                "VALUES (?, ?, 'attachment')",
                (item_id, to),
            )
        attention = _join(notes)
        _entry(
            self.conn,
            self.batch_id,
            f,
            outcome="imported",
            reason=None,
            attention=attention,
            item_id=item_id,
            digest=stored.digest,
            size=stored.size,
            when_basis=basis,
        )
        _count(
            self.conn,
            self.batch_id,
            imported=1,
            attention=int(attention is not None),
            size=stored.size,
        )
        self._beat_if_due()
        self.done[f.rel_path] = _Done("imported", item_id, None, None)

    def _fail(self, f: Found, reason: str, notes: list[str]) -> None:
        attention = _join(notes)
        with write_tx(self.conn):
            _require_running(self.conn, self.batch_id)
            _entry(
                self.conn, self.batch_id, f, outcome="failed", reason=reason, attention=attention
            )
            _count(self.conn, self.batch_id, failed=1, attention=int(attention is not None))
            self._beat_if_due()
        self.done[f.rel_path] = _Done("failed", None, None, reason)

    # ----- storing the bytes -----

    def _store(self, f: Found, path: Path) -> _Stored:
        """Keep every file (D4): as a text original, or as an artifact with a note."""
        kind: Kind = f.kind or "file"
        media = f.media_type or "application/octet-stream"
        plain = media.split(";", 1)[0].strip()
        if kind in ("note", "text"):
            if f.size > TEXT_CAP_BYTES:  # Found.attention already says so
                return self._as_file(path, plain, [])
            try:
                text = read_note(path)
            except OSError as e:
                raise _SourceError(e) from e
            except NotText as e:
                note = OVER_TEXT_CAP if str(e) == OVER_TEXT_CAP else NOT_UTF8
                return self._as_file(path, plain, [note])
            raw = text.encode("utf-8")
            return _Stored("text", media, text, hashlib.sha256(raw).hexdigest(), len(raw), [])
        try:
            mismatch = check_content(path, kind, media)
        except OSError as e:
            raise _SourceError(e) from e
        except Exception as e:  # what a file contains never fails it (D4)
            mismatch = f"its content could not be checked ({type(e).__name__})"
        if mismatch is not None:
            return self._as_file(path, "application/octet-stream", [mismatch])
        return self._as_file(path, media, [], form=_FORMS[kind])

    def _as_file(self, path: Path, media: str, notes: list[str], form: Form = "file") -> _Stored:
        """Stream the file once through the artifact writer, which hashes and fsyncs it."""
        try:
            fh = path.open("rb")
        except OSError as e:
            raise _SourceError(e) from e
        with fh, self.artifacts.writer(max_bytes=self.max_bytes) as w:
            while True:
                try:
                    chunk = fh.read(CHUNK)
                except OSError as e:
                    raise _SourceError(e) from e
                if not chunk:
                    break
                w.write(chunk)
                self._beat_if_due()
        return _Stored(form, media, None, w.digest, w.size, notes)

    # ----- links -----

    def _links(self, text: str, note_rel: str) -> tuple[list[str], list[str]]:
        """Item ids the note's links point at, and attention notes for the rest."""
        targets: list[str] = []
        notes: list[str] = []
        for target in note_links(text):
            if not posixpath.splitext(posixpath.basename(target))[1]:
                continue  # a link to a note by name: links between notes are not kept (F11)
            rel = self.index.resolve(target, note_rel)
            if rel is None:
                notes.append(f"link to '{target}' not found")
                continue
            if rel.lower().endswith(_NOTE_SUFFIXES):
                continue
            to = self._link_to(rel)
            if to is not None:
                if to not in targets:
                    targets.append(to)
                continue
            done = self.done.get(rel)
            if done is not None and (done.reason or "").startswith(NOT_SELECTED):
                notes.append(f"link to '{target}', which is not in this batch and not held yet")
            else:
                notes.append(f"link to '{target}', which was not imported")
        return targets, notes

    def _link_to(self, rel: str) -> str | None:
        done = self.done.get(rel)
        if done is not None and (done.item_id or done.same_as):
            return done.item_id or done.same_as
        row = self.conn.execute(_EARLIER_TARGET, (storable_name(rel), self.batch_id)).fetchone()
        return None if row is None else str(row[0])


def _free_bytes(cfg: Config) -> int:
    st = os.statvfs(cfg.data_root / "holdings")
    return st.f_bavail * st.f_frsize


def copy_batch(
    cfg: Config,
    conn: sqlite3.Connection,
    artifacts: ArtifactStore,
    audit: AuditLog,
    batch_id: str,
    opts: ImportOptions,
    found: list[Found],
) -> None:
    """Every Found with a kind becomes an imported, skipped or failed entry; ends 'verifying'.

    Non-notes go first and notes last, so a note's links can point at item ids; within each,
    rel_path order. A source read error fails that file only. Any error writing into Clear
    (disk full included) stops the copy and propagates; the batch is then reverted.
    """
    todo = [f for f in found if f.kind is not None]
    require_space(_free_bytes(cfg), sum(f.size for f in todo))
    todo.sort(key=lambda f: (f.kind == "note", f.rel_path))
    copy = _Copy(cfg, conn, artifacts, audit, batch_id, opts, found)
    for f in todo:
        copy.file(f)
    with write_tx(conn):
        cur = conn.execute(
            "UPDATE import_batch SET status = 'verifying', beat_at = ? "
            "WHERE id = ? AND status = 'running'",
            (_now(), batch_id),
        )
        if cur.rowcount != 1:
            raise BatchNotRunning(f"import {batch_id} is no longer running")
