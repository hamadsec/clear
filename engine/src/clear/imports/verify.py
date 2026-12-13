"""Verifying a written batch against its folder (FR-14.3 to FR-14.6).

Four checks, in order: the counts reconcile against a second walk of the whole folder; every
stored file matches its digest; every stored note matches its digest; a sample is read back and
compared byte for byte with the folder. Each failed check adds one line to `problems`, and any
problem means the batch is reverted. The lines name the check and counts, never a path: paths
go only into the batch's entries (as attention notes) and from there into the report.

The batch stays 'verifying' throughout. Every write first checks that it still is, under the
write lock, and the batch beats while it is verified (pre-flight F4).
"""

import hashlib
import io
import os
import random
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from clear.artifacts import CHUNK, ArtifactDamaged, ArtifactMissing, ArtifactStore
from clear.config import Config
from clear.db import write_tx
from clear.imports.batch import BEAT_SECONDS, ENTRY_CHUNK, BatchNotRunning, beat_batch
from clear.imports.source import Found, walk_source
from clear.items import ItemStore, storable_name

APPEARED = "appeared during the import; run the import again to bring it in"
REMOVED = "removed from the folder during the import"
CHANGED = "changed during the import; Clear holds the version read first"
MISSING = "its stored copy is missing"
DAMAGED = "its stored copy does not match its digest"
TEXT_DAMAGED = "its stored text does not match its digest"
SAMPLE_DIFFERS = "read back differently from the folder, which had not changed"
UNREADABLE = "could not be read again to compare"
GONE_BEFORE_SAMPLE = "picked for the sample but gone from the folder before it could be compared"
# Sample notes for an item picked but not compared: the report counts them as not compared.
NOT_COMPARED = (UNREADABLE, GONE_BEFORE_SAMPLE)


@dataclass(frozen=True)
class Verification:
    problems: list[str]  # any entry -> the batch is reverted
    sample_size: int  # items actually read back and compared, never more
    sample_mismatches: int
    sample_seed: int


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _same_bytes(a: BinaryIO, b: BinaryIO, beat: Callable[[], None]) -> bool:
    """Compare two streams chunk by chunk, never holding a whole file in memory."""
    while True:
        x = a.read(CHUNK)
        y = b.read(CHUNK)
        beat()
        if x != y:  # buffered reads return whole chunks until the end of the file
            return False
        if not x:
            return True


class _Verify:
    def __init__(
        self,
        cfg: Config,
        conn: sqlite3.Connection,
        artifacts: ArtifactStore,
        batch_id: str,
        source: Path,
    ) -> None:
        self.cfg = cfg
        self.conn = conn
        self.artifacts = artifacts
        self.batch_id = batch_id
        self.source = source
        self.last_beat = time.monotonic()
        self.problems: list[str] = []

    # ----- the beat and the status guard -----

    def beat(self) -> None:
        if time.monotonic() - self.last_beat >= BEAT_SECONDS:
            if not beat_batch(self.conn, self.batch_id, status="verifying"):
                raise BatchNotRunning(f"import {self.batch_id} is no longer verifying")
            self.last_beat = time.monotonic()

    def _require_verifying(self) -> None:
        row = self.conn.execute(
            "SELECT status FROM import_batch WHERE id = ?", (self.batch_id,)
        ).fetchone()
        if row is None or row[0] != "verifying":
            raise BatchNotRunning(f"import {self.batch_id} is no longer verifying")

    # ----- writing -----

    def add_notes(self, notes: list[tuple[str, str]]) -> None:
        """Add attention notes to entries (rel_path, note); a note already there is not doubled."""
        for start in range(0, len(notes), ENTRY_CHUNK):
            with write_tx(self.conn):
                self._require_verifying()
                for rel, note in notes[start : start + ENTRY_CHUNK]:
                    row = self.conn.execute(
                        "SELECT attention FROM import_entry WHERE batch_id = ? AND rel_path = ?",
                        (self.batch_id, rel),
                    ).fetchone()
                    if row is None:
                        continue
                    old: str | None = row[0]
                    if old is not None and note in old:
                        continue
                    self.conn.execute(
                        "UPDATE import_entry SET attention = ? WHERE batch_id = ? AND rel_path = ?",
                        (note if old is None else f"{old}; {note}", self.batch_id, rel),
                    )
                    if old is None:
                        self.conn.execute(
                            "UPDATE import_batch SET attention = attention + 1 WHERE id = ?",
                            (self.batch_id,),
                        )
                beat_batch(self.conn, self.batch_id, status="verifying")
                self.last_beat = time.monotonic()

    def add_appeared(self, appeared: list[Found]) -> None:
        """A file that appeared since the walk is a skipped entry, so nothing is unaccounted."""
        for start in range(0, len(appeared), ENTRY_CHUNK):
            chunk = appeared[start : start + ENTRY_CHUNK]
            with write_tx(self.conn):
                self._require_verifying()
                for f in chunk:
                    self.conn.execute(
                        "INSERT INTO import_entry (batch_id, rel_path, outcome, reason, "
                        "byte_size, mtime_ns, attention) VALUES (?, ?, 'skipped', ?, ?, ?, ?)",
                        (
                            self.batch_id,
                            storable_name(f.rel_path),
                            APPEARED,
                            f.size,
                            f.mtime_ns,
                            f.attention,
                        ),
                    )
                flagged = sum(1 for f in chunk if f.attention)
                self.conn.execute(
                    "UPDATE import_batch SET found = found + ?, skipped = skipped + ?, "
                    "attention = attention + ? WHERE id = ?",
                    (len(chunk), len(chunk), flagged, self.batch_id),
                )
                beat_batch(self.conn, self.batch_id, status="verifying")
                self.last_beat = time.monotonic()

    # ----- 1. counts reconcile -----

    def reconcile(self) -> None:
        entries = {
            r["rel_path"]: r
            for r in self.conn.execute(
                "SELECT rel_path, outcome, byte_size, mtime_ns FROM import_entry "
                "WHERE batch_id = ?",
                (self.batch_id,),
            )
        }
        now = {storable_name(f.rel_path): f for f in walk_source(self.source, self.cfg)}
        self.beat()
        self.add_appeared([f for rel, f in now.items() if rel not in entries])
        notes = [(rel, REMOVED) for rel in entries if rel not in now]
        for rel, e in entries.items():
            f = now.get(rel)
            if e["outcome"] == "imported" and f is not None:
                if (f.size, f.mtime_ns) != (e["byte_size"], e["mtime_ns"]):
                    notes.append((rel, CHANGED))
        self.add_notes(notes)
        self._check_counts()

    def _check_counts(self) -> None:
        b = self.conn.execute(
            "SELECT found, imported, skipped, failed, attention FROM import_batch WHERE id = ?",
            (self.batch_id,),
        ).fetchone()
        n = self.conn.execute(
            "SELECT count(*), "
            "coalesce(sum(outcome = 'imported'), 0), coalesce(sum(outcome = 'skipped'), 0), "
            "coalesce(sum(outcome = 'failed'), 0), coalesce(sum(attention IS NOT NULL), 0), "
            "coalesce(sum(outcome = 'imported' AND item_id IS NULL), 0) "
            "FROM import_entry WHERE batch_id = ?",
            (self.batch_id,),
        ).fetchone()
        items = self.conn.execute(
            "SELECT count(*) FROM item WHERE import_batch_id = ?", (self.batch_id,)
        ).fetchone()[0]
        wrong: list[str] = []
        total = b["imported"] + b["skipped"] + b["failed"]
        if not b["found"] == total == n[0]:
            wrong.append(f"found {b['found']}, imported + skipped + failed {total}, entries {n[0]}")
        for i, name in enumerate(("imported", "skipped", "failed", "attention"), start=1):
            if b[name] != n[i]:
                wrong.append(f"{name} {b[name]} but {n[i]} entries")
        if n[5] or items != n[1]:
            wrong.append(f"{n[1]} imported entries but {items} items")
        if wrong:
            self.problems.append("the count check failed: " + "; ".join(wrong))

    # ----- 2. every stored file -----

    def check_files(self) -> None:
        rows = self.conn.execute(
            "SELECT e.rel_path, e.digest, o.artifact_digest FROM import_entry e "
            "JOIN original o ON o.item_id = e.item_id "
            "WHERE e.batch_id = ? AND e.outcome = 'imported' AND o.artifact_digest IS NOT NULL "
            "ORDER BY e.rel_path",
            (self.batch_id,),
        ).fetchall()
        notes: list[tuple[str, str]] = []
        for r in rows:
            try:
                self.artifacts.verify(r["artifact_digest"])
                if r["digest"] != r["artifact_digest"]:
                    notes.append((r["rel_path"], DAMAGED))
            except ArtifactMissing:
                notes.append((r["rel_path"], MISSING))
            except ArtifactDamaged:
                notes.append((r["rel_path"], DAMAGED))
            self.beat()
        self.add_notes(notes)
        if notes:
            self.problems.append(
                f"the digest check failed: {len(notes)} of {_plural(len(rows), 'stored file')} "
                "missing or not matching their digests"
            )

    # ----- 3. every note -----

    def check_notes(self) -> None:
        total = 0
        notes: list[tuple[str, str]] = []
        for r in self.conn.execute(
            "SELECT e.rel_path, e.digest, o.text FROM import_entry e "
            "JOIN original o ON o.item_id = e.item_id "
            "WHERE e.batch_id = ? AND e.outcome = 'imported' AND o.text IS NOT NULL "
            "ORDER BY e.rel_path",
            (self.batch_id,),
        ):  # one note's text in memory at a time
            total += 1
            if hashlib.sha256(r["text"].encode("utf-8")).hexdigest() != r["digest"]:
                notes.append((r["rel_path"], TEXT_DAMAGED))
        self.add_notes(notes)
        if notes:
            self.problems.append(
                f"the note check failed: {len(notes)} of {_plural(total, 'stored note')} "
                "not matching their digests"
            )

    # ----- 4. a sample read back -----

    def check_sample(self, seed: int) -> tuple[int, int]:
        """Return (items compared, mismatches). Only compared items count as read back.

        Fewer than half of the picked items compared is a problem: the folder could not be
        checked (pre-flight review I1). One unreadable file stays an attention note.
        """
        imported = self.conn.execute(
            "SELECT rel_path, item_id, byte_size, mtime_ns FROM import_entry "
            "WHERE batch_id = ? AND outcome = 'imported' ORDER BY rel_path",
            (self.batch_id,),
        ).fetchall()
        size = min(len(imported), self.cfg.import_sample_size)
        picked = random.Random(seed).sample(imported, size)  # noqa: S311 - a sample, not a secret
        store = ItemStore(self.conn, self.artifacts, recover=False)
        compared = 0
        mismatches = 0
        notes: list[tuple[str, str]] = []
        for e in picked:
            rel = e["rel_path"]
            path = self.source / rel
            try:
                st = os.stat(path)
            except FileNotFoundError:
                notes.append((rel, GONE_BEFORE_SAMPLE))
                continue
            except OSError:
                notes.append((rel, UNREADABLE))
                continue
            unchanged = (st.st_size, st.st_mtime_ns) == (e["byte_size"], e["mtime_ns"])
            try:
                same = self._read_back(store, e["item_id"], path)
            except FileNotFoundError:
                notes.append((rel, GONE_BEFORE_SAMPLE))
                continue
            except OSError:
                notes.append((rel, UNREADABLE))
                continue
            compared += 1
            if same:
                continue
            if unchanged:
                mismatches += 1
                notes.append((rel, SAMPLE_DIFFERS))
            else:
                notes.append((rel, CHANGED))
        self.add_notes(notes)
        if compared * 2 < size:
            self.problems.append(
                f"the sample check failed: only {compared} of {_plural(size, 'sampled item')} "
                "could be read again from the folder and compared"
            )
        if mismatches:
            self.problems.append(
                f"the sample check failed: {mismatches} of {_plural(compared, 'item')} read back "
                "differently from a folder file that had not changed"
            )
        return compared, mismatches

    def _read_back(self, store: ItemStore, item_id: str | None, path: Path) -> bool:
        """The item as Clear holds it, compared with the folder's file; OSError: the folder's."""
        item = store.get(item_id, include_pending=True) if item_id else None
        if item is None:
            return False
        held: BinaryIO
        if item.text is not None:
            held = io.BytesIO(item.text.encode("utf-8"))
        elif item.artifact_digest is not None:
            try:
                held = self.artifacts.path(item.artifact_digest).open("rb")
            except OSError:
                return False  # Clear's copy is gone: a difference, not a folder problem
        else:
            return False
        with held, path.open("rb") as fh:
            return _same_bytes(held, fh, self.beat)


def verify_batch(
    cfg: Config,
    conn: sqlite3.Connection,
    artifacts: ArtifactStore,
    batch_id: str,
    source: Path,
    *,
    seed: int,
) -> Verification:
    """Check a 'verifying' batch against its folder; the batch is left 'verifying'.

    Raises BatchNotRunning if the batch stops being 'verifying' (another process took it).
    """
    v = _Verify(cfg, conn, artifacts, batch_id, source)
    if not beat_batch(conn, batch_id, status="verifying"):
        raise BatchNotRunning(f"import {batch_id} is not verifying")
    v.reconcile()
    v.check_files()
    v.check_notes()
    compared, mismatches = v.check_sample(seed)
    return Verification(
        problems=v.problems, sample_size=compared, sample_mismatches=mismatches, sample_seed=seed
    )
