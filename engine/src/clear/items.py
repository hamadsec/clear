"""Items, their immutable originals and the change log, in one database."""

import builtins
import os
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from clear.artifacts import ArtifactMissing, ArtifactStore
from clear.db import write_tx
from clear.layers import Actor, Form, Layer
from clear.search.words import forget_locked_text


@dataclass(frozen=True)
class Item:
    id: str
    form: Form
    layer: Layer
    layer_basis: str
    layer_confirmed: bool
    origin: str
    actor: str
    captured_at: str
    recorded_at: str
    text: str | None
    artifact_digest: str | None
    media_type: str
    byte_size: int
    client_capture_id: str | None
    import_batch_id: str | None = None


# An item of an import batch that has not completed is pending: hidden from readers.
_VISIBLE = (
    "(i.import_batch_id IS NULL OR EXISTS (SELECT 1 FROM import_batch b "
    "WHERE b.id = i.import_batch_id AND b.status = 'complete'))"
)

_SELECT = (
    "SELECT i.id, i.form, i.layer, i.layer_basis, i.layer_confirmed, i.origin, i.actor, "
    "i.captured_at, i.recorded_at, o.text, o.artifact_digest, o.media_type, o.byte_size, "
    "i.client_capture_id, i.import_batch_id FROM item i JOIN original o ON o.item_id = i.id"
)


_COUNT = "SELECT count(*) FROM item i"

# The kinds the "My items" page filters by (Phase 4 Task 4). Fixed in code, in one map (review
# M12): each kind is one SQL condition on the item row, for the list, and the same condition in
# Python, for search, which filters items it has already read. An imported photo is both a
# photo and imported. test_one_kind_map_serves_items_and_search checks the two agree.
Kind = Literal["note", "photo", "voice", "document", "imported"]
_KIND_RULES: dict[Kind, tuple[str, Callable[[Item], bool]]] = {
    "note": (
        "i.form = 'text' AND i.import_batch_id IS NULL",
        lambda i: i.form == "text" and i.import_batch_id is None,
    ),
    "photo": ("i.form = 'image'", lambda i: i.form == "image"),
    "voice": ("i.form = 'audio'", lambda i: i.form == "audio"),
    "document": ("i.form IN ('document', 'file')", lambda i: i.form in ("document", "file")),
    "imported": ("i.import_batch_id IS NOT NULL", lambda i: i.import_batch_id is not None),
}
KINDS: dict[Kind, str] = {kind: sql for kind, (sql, _) in _KIND_RULES.items()}


def kinds_of(item: Item) -> frozenset[Kind]:
    """Every kind the item is, by the same rules as KINDS."""
    return frozenset(kind for kind, (_, test) in _KIND_RULES.items() if test(item))


# Stray files older than this are swept: a capture or import still writing is never so old.
SWEEP_AGE = timedelta(hours=1)


# The one rule for which files in artifacts/ are referenced. Today only an original refers to
# a file. A table that later stores a file reference (a derived page image, a converted audio
# file) must be added here with UNION ALL, or the sweep deletes its files within the hour and a
# retract or revert removes them. Interpretation (readings, proposals, facts) adds none: a
# reading is a text row, not a file. test_con_6_no_table_names_an_artifact_outside_the_rule
# fails on any new column named *digest*, with "a new artifact reference must be added to
# _REFERENCED in items.py".
_REFERENCED = "SELECT artifact_digest AS digest FROM original WHERE artifact_digest IS NOT NULL"


def artifact_referenced(conn: sqlite3.Connection, digest: str) -> bool:
    """Whether any row refers to the file `digest` in artifacts/ (see `_REFERENCED`).

    The only test of "may this file be removed?": retract, recover, sweep and import revert
    all ask it, under the write lock, before they set a file aside or delete it.
    """
    sql = "SELECT 1 FROM (" + _REFERENCED + ") WHERE digest = ? LIMIT 1"  # noqa: S608 - constant
    return conn.execute(sql, (digest,)).fetchone() is not None


def referenced_artifacts(conn: sqlite3.Connection) -> builtins.list[str]:
    """Every referenced file's digest, sorted, each once (the same rule as artifact_referenced)."""
    sql = "SELECT DISTINCT digest FROM (" + _REFERENCED + ") ORDER BY digest"  # noqa: S608 - constant
    return [r[0] for r in conn.execute(sql)]


def visible_count(conn: sqlite3.Connection) -> int:
    """How many items readers can see: pending import items are not counted.

    A database from before imports existed (no import_batch table) counts every item.
    """
    has_batches = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'import_batch'"
    ).fetchone()
    where = f" WHERE {_VISIBLE}" if has_batches else ""
    return int(conn.execute(_COUNT + where).fetchone()[0])


def storable_name(rel: str) -> str:
    """A file name as text SQLite can bind: bytes that are not valid UTF-8 show as \\xNN."""
    return os.fsencode(rel).decode("utf-8", "backslashreplace")


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _item(r: sqlite3.Row) -> Item:
    return Item(
        id=r["id"],
        form=r["form"],
        layer=r["layer"],
        layer_basis=r["layer_basis"],
        layer_confirmed=bool(r["layer_confirmed"]),
        origin=r["origin"],
        actor=r["actor"],
        captured_at=r["captured_at"],
        recorded_at=r["recorded_at"],
        text=r["text"],
        artifact_digest=r["artifact_digest"],
        media_type=r["media_type"],
        byte_size=r["byte_size"],
        client_capture_id=r["client_capture_id"],
        import_batch_id=r["import_batch_id"],
    )


def _change(
    conn: sqlite3.Connection, *, actor: str, op: str, item_id: str, digest: str | None
) -> None:
    conn.execute(
        "INSERT INTO change (id, at, actor, op, item_id, mechanism, proposal_id, digest) "
        "VALUES (?, ?, ?, ?, ?, 'code', NULL, ?)",
        (str(uuid.uuid7()), _now(), actor, op, item_id, digest),
    )


class ItemStore:
    def __init__(
        self, conn: sqlite3.Connection, artifacts: ArtifactStore, *, recover: bool = False
    ) -> None:
        """Constructing a store writes nothing. Recovery runs once, where the api starts
        (`start_stores` calls `recover()`); a per-request store must not run it, as it could put
        back a file another request's retract has just set aside."""
        self.conn = conn
        self.artifacts = artifacts
        if recover:
            self.recover()

    def recover(self) -> int:
        """Settle files a crashed retract left in tmp/; return how many were restored.

        Under the write lock, so a retract in another process has either committed or not begun.
        A set-aside file whose digest an original still references goes back; any other is
        deleted.
        """
        restored = 0
        with write_tx(self.conn):
            for aside in sorted((self.artifacts.root / "tmp").glob("*.retracting")):
                digest = aside.name.split(".")[0]
                try:
                    final = self.artifacts.path(digest)
                except ValueError:
                    continue
                if artifact_referenced(self.conn, digest) and not final.exists():
                    self.artifacts.restore(digest, aside)
                    restored += 1
                else:
                    aside.unlink(missing_ok=True)
        return restored

    def sweep(self, *, older_than: timedelta, now: datetime) -> int:
        """Delete stray files: artifacts no original references and leftover temporary files
        in tmp/, each last modified more than `older_than` before `now`. Return how many.

        A crash between writing a file and inserting its row leaves such an artifact; a
        crashed writer leaves a temporary file. Each is checked again under the write lock,
        so an insert either has committed (the file is referenced) or will find the file gone
        and refuse. A writer that reuses a file refreshes its modified time first (and writes
        the file anew if it is gone), so a file a capture or an import is about to reference
        is never taken. Set-aside `.retracting` files are left to recover().
        """
        cutoff = (now - older_than).timestamp()

        def old(p: Path) -> bool:
            try:
                return p.stat().st_mtime < cutoff
            except FileNotFoundError:
                return False

        def referenced(digest: str) -> bool:
            return artifact_referenced(self.conn, digest)

        # Candidates first, without the lock: the store can hold many old, referenced files.
        stray = [
            d for d in self.artifacts.digests() if old(self.artifacts.path(d)) and not referenced(d)
        ]
        leftovers = [
            p
            for p in sorted((self.artifacts.root / "tmp").iterdir())
            if p.is_file() and not p.name.endswith(".retracting") and old(p)
        ]
        removed = 0
        with write_tx(self.conn):
            for d in stray:
                if referenced(d):
                    continue
                # Moved aside first and its time read there: a writer that touched the file
                # before the move gets it back; one that comes after finds no file and writes
                # it anew. A crash in between leaves a `.retracting` file for recover().
                aside = self.artifacts.set_aside(d)
                if aside is None:
                    continue
                if old(aside):
                    aside.unlink()
                    removed += 1
                else:
                    self.artifacts.restore(d, aside)
            for p in leftovers:
                if old(p):
                    p.unlink(missing_ok=True)
                    removed += 1
        return removed

    def insert(
        self, item: Item, *, also: Callable[[sqlite3.Connection], None] | None = None
    ) -> None:
        """Write the item, its original and a change row in one transaction, with `also`
        (the capture's risk flag) inside the same transaction.

        The caller has already put any artifact bytes in the artifact store.
        """
        with write_tx(self.conn):
            self.insert_rows(item, op="capture.create")
            if also is not None:
                also(self.conn)

    def insert_rows(self, item: Item, *, op: str) -> None:
        """The item, its original and a change row. The caller holds `write_tx`.

        Raises ArtifactMissing under that lock if the artifact file is gone (a concurrent
        retract or revert took it), so a stored item never points at a missing file.
        """
        self.conn.execute(
            "INSERT INTO item (id, form, layer, layer_basis, layer_confirmed, origin, actor, "
            "captured_at, recorded_at, client_capture_id, import_batch_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                item.id,
                item.form,
                item.layer,
                item.layer_basis,
                int(item.layer_confirmed),
                item.origin,
                item.actor,
                item.captured_at,
                item.recorded_at,
                item.client_capture_id,
                item.import_batch_id,
            ),
        )
        self.conn.execute(
            "INSERT INTO original (item_id, text, artifact_digest, media_type, byte_size) "
            "VALUES (?,?,?,?,?)",
            (item.id, item.text, item.artifact_digest, item.media_type, item.byte_size),
        )
        if (
            item.artifact_digest is not None
            and not self.artifacts.path(item.artifact_digest).exists()
        ):
            raise ArtifactMissing(f"artifact {item.artifact_digest} is missing")
        _change(
            self.conn,
            actor=item.actor,
            op=op,
            item_id=item.id,
            digest=item.artifact_digest,
        )

    def get(self, item_id: str, *, include_pending: bool = False) -> Item | None:
        sql = _SELECT + " WHERE i.id = ?" + ("" if include_pending else f" AND {_VISIBLE}")
        r = self.conn.execute(sql, (item_id,)).fetchone()
        return _item(r) if r else None

    def by_client_capture_id(self, cid: str) -> Item | None:
        r = self.conn.execute(_SELECT + " WHERE i.client_capture_id = ?", (cid,)).fetchone()
        return _item(r) if r else None

    def list(self, *, before: str | None, limit: int, kind: Kind | None = None) -> list[Item]:
        where = [_VISIBLE]
        args: builtins.list[object] = []
        if kind is not None:
            where.append(f"({KINDS[kind]})")
        if before is not None:
            where.append("i.id < ?")
            args.append(before)
        sql = _SELECT + " WHERE " + " AND ".join(where) + " ORDER BY i.id DESC LIMIT ?"
        rows = self.conn.execute(sql, (*args, limit))
        return [_item(r) for r in rows.fetchall()]

    def count(self, *, kind: Kind | None) -> int:
        """How many items readers can see, of `kind` or of every kind."""
        where = _VISIBLE if kind is None else f"{_VISIBLE} AND ({KINDS[kind]})"
        return int(self.conn.execute(_COUNT + " WHERE " + where).fetchone()[0])

    def retract(self, item_id: str, actor: Actor) -> bool:
        # The file is moved aside under the write lock, so a concurrent insert (which checks
        # for the file under the same lock) either sees it, or sees it gone and refuses.
        aside: Path | None = None
        digest: str | None = None
        try:
            with write_tx(self.conn):
                row = self.conn.execute(
                    "SELECT artifact_digest FROM original WHERE item_id = ?", (item_id,)
                ).fetchone()
                if row is None:
                    return False
                digest = row["artifact_digest"]
                # A locked text's words go with it, in the same transaction (a no-op elsewhere).
                forget_locked_text(self.conn, item_id)
                # The item's actions and their sources go with it by cascade. Another item that
                # held the same obligation as a source (FR-18.4) is marked changed, so the gate
                # gives it its own action at its next cycle instead of losing it.
                self.conn.execute(
                    "UPDATE interpret_state SET updated_at = ? WHERE item_id IN (SELECT s.item_id "
                    "FROM action_source s JOIN action a ON a.id = s.action_id WHERE a.item_id = ?)",
                    (datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), item_id),
                )
                self.conn.execute("DELETE FROM item WHERE id = ?", (item_id,))
                _change(
                    self.conn, actor=actor.name, op="item.retract", item_id=item_id, digest=digest
                )
                if digest is not None and not artifact_referenced(self.conn, digest):
                    aside = self.artifacts.set_aside(digest)
        except BaseException as exc:
            try:
                if aside is not None and digest is not None:
                    self.artifacts.restore(digest, aside)
            except Exception as restore_error:
                # The original error stays the one raised; recover() settles the file later.
                exc.add_note(f"restoring the set-aside artifact also failed: {restore_error!r}")
            finally:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
            raise
        if aside is not None:
            aside.unlink(missing_ok=True)
        return True

    def changes(self, item_id: str) -> builtins.list[sqlite3.Row]:
        """The item's changes in the order each process recorded them. Ids are UUID v7, which
        Python keeps rising within a process even when the wall clock steps back (RFC 9562
        method 1); `at` is the clock's reading and may not (NFR-7.1). Two rows written by two
        processes within one millisecond may come in either order."""
        return self.conn.execute(
            "SELECT * FROM change WHERE item_id = ? ORDER BY id", (item_id,)
        ).fetchall()
