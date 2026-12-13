"""Undoing an import as a unit (FR-14.8), recovering interrupted ones, and sweeping stray files.

A revert removes every item of the batch, 500 per write transaction, so a phone capture waits
at most for one chunk. Each artifact file goes only when no other original in holdings still
references it, set aside under the write lock and unlinked after the commit (Phase 1's retract
pattern): a file a later capture or another batch shares stays (CON-6.5). The batch's
`import_entry` rows and report go with it, so file paths do not outlive the revert; the counts
stay, so the history still says an import of N files happened and was undone.

The API route and the CLI both call `revert_batch`; there is no second implementation.
"""

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast

from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.db import write_tx
from clear.imports.batch import ACTOR, STALE_SECONDS, beat_batch
from clear.items import SWEEP_AGE, ItemStore
from clear.layers import Actor

CHUNK = 500
UNDONE = "Undone on request."
INTERRUPTED = "Stopped before it finished (interrupted); undone."
_LIVE = ("running", "verifying", "reverting")

BatchState = Literal["running", "verifying", "complete", "reverting", "reverted", "interrupted"]


class ImportRunning(Exception):
    """The batch is still being written, verified or reverted by a live process."""


class RevertRefused(Exception):
    """Another import that is not reverted relies on this one; undo that one first."""


class NoSuchImport(Exception):
    pass


@dataclass(frozen=True)
class RevertSummary:
    batch_id: str
    items_removed: int
    artifacts_removed: int


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def batch_state(row: sqlite3.Row, now: datetime) -> BatchState:
    """The stored status, except that a live status whose beat is STALE_SECONDS old or more
    is 'interrupted': the process that owned the batch has gone."""
    status = cast(BatchState, row["status"])
    if status in _LIVE and now - _parse(row["beat_at"]) >= timedelta(seconds=STALE_SECONDS):
        return "interrupted"
    return status


def _row(conn: sqlite3.Connection, batch_id: str) -> sqlite3.Row:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM import_batch WHERE id = ?", (batch_id,)
    ).fetchone()
    if row is None:
        raise NoSuchImport(f"There is no import {batch_id}.")
    return row


# Another batch, not reverted, with an entry "same content as" one of this batch's items, or
# an item linked (attachment, revision) to one of them.
_DEPENDENT = (
    "SELECT b.name, b.started_at FROM import_batch b "
    "WHERE b.id != :id AND b.status != 'reverted' AND ("
    " EXISTS (SELECT 1 FROM import_entry e JOIN item t ON t.id = e.same_as_item "
    "  WHERE e.batch_id = b.id AND t.import_batch_id = :id)"
    " OR EXISTS (SELECT 1 FROM item f JOIN item_link l ON l.from_item = f.id "
    "  JOIN item t ON t.id = l.to_item WHERE f.import_batch_id = b.id AND t.import_batch_id = :id)"
    ") ORDER BY b.started_at DESC, b.id DESC LIMIT 1"
)


def _refuse(conn: sqlite3.Connection, row: sqlite3.Row, now: datetime, force_live: bool) -> None:
    state = batch_state(row, now)
    if state == "reverting":
        raise ImportRunning("This import is being undone right now; wait for that to finish.")
    if state in ("running", "verifying") and not force_live:
        raise ImportRunning("This import is still running; wait for it to finish.")
    dep = conn.execute(_DEPENDENT, {"id": row["id"]}).fetchone()
    if dep is not None:
        when = _parse(dep["started_at"]).strftime("%Y-%m-%d %H:%M UTC")
        raise RevertRefused(
            f"Undo the import '{dep['name']}' of {when} first; it relies on this one."
        )


def _remove_chunk(
    conn: sqlite3.Connection,
    artifacts: ArtifactStore,
    audit: AuditLog,
    batch_id: str,
    actor: Actor,
) -> tuple[int, int]:
    """Remove up to CHUNK items of the batch in one write transaction; (items, files) removed.

    The audit lines come first, then the rows, as for every other change. A file goes only
    when no original references it any more: set aside under the lock, unlinked after commit.
    """
    rows = conn.execute(
        "SELECT i.id, o.artifact_digest FROM item i LEFT JOIN original o ON o.item_id = i.id "
        "WHERE i.import_batch_id = ? ORDER BY i.id LIMIT ?",
        (batch_id, CHUNK),
    ).fetchall()
    if not rows:
        return 0, 0
    purpose = f"import-revert:{batch_id}"
    for r in rows:
        audit.append(
            actor=actor.name, purpose=purpose, op="item.retract", item_id=r[0], digest=r[1]
        )
    asides: list[tuple[str, Path]] = []
    removed = 0
    try:
        with write_tx(conn):
            if not beat_batch(conn, batch_id, status="reverting"):
                raise ImportRunning(f"import {batch_id} stopped being reverted by this process")
            digests: list[str] = []
            for item_id, digest in rows:
                cur = conn.execute(
                    "DELETE FROM item WHERE id = ? AND import_batch_id = ?", (item_id, batch_id)
                )
                if cur.rowcount != 1:
                    continue  # retracted on its own meanwhile
                removed += 1
                conn.execute(
                    "INSERT INTO change (id, at, actor, op, item_id, mechanism, proposal_id, "
                    "digest) VALUES (?, ?, ?, 'item.retract', ?, 'code', NULL, ?)",
                    (str(uuid.uuid7()), _now(), actor.name, item_id, digest),
                )
                if digest is not None and digest not in digests:
                    digests.append(digest)
            for digest in digests:
                still = conn.execute(
                    "SELECT 1 FROM original WHERE artifact_digest = ? LIMIT 1", (digest,)
                ).fetchone()
                if still is None:
                    aside = artifacts.set_aside(digest)
                    if aside is not None:
                        asides.append((digest, aside))
    except BaseException as exc:
        # write_tx has rolled back: the items are back, so their files go back too.
        for digest, aside in asides:
            try:
                artifacts.restore(digest, aside)
            except Exception as restore_error:
                # The original error stays the one raised; recover() settles the file later.
                exc.add_note(f"restoring a set-aside artifact also failed: {restore_error!r}")
        raise
    for _, aside in asides:
        aside.unlink(missing_ok=True)
    return removed, len(asides)


def revert_batch(
    conn: sqlite3.Connection,
    artifacts: ArtifactStore,
    audit: AuditLog,
    *,
    batch_id: str,
    actor: Actor,
    now: datetime,
    force_live: bool = False,
) -> RevertSummary:
    """Remove the batch as a unit, or finish removing it after a crash.

    Raises NoSuchImport; ImportRunning if the batch is live (running or verifying with a fresh
    beat, unless `force_live`, which only run_import sets for its own batch) or another revert
    of it is under way; RevertRefused if another batch that is not reverted relies on it. A
    batch already reverted gives a zero summary. `now` decides whether a beat is stale.
    """
    row = _row(conn, batch_id)
    if row["status"] == "reverted":
        return RevertSummary(batch_id, 0, 0)
    _refuse(conn, row, now, force_live)
    audit.append(actor=actor.name, purpose=f"import-revert:{batch_id}", op="import.revert")
    with write_tx(conn):
        row = _row(conn, batch_id)
        if row["status"] == "reverted":  # another process finished it meanwhile
            return RevertSummary(batch_id, 0, 0)
        _refuse(conn, row, now, force_live)
        # The outcome a failed run stored is kept; a complete batch now says it was undone.
        conn.execute(
            "UPDATE import_batch SET status = 'reverting', beat_at = ?, outcome = CASE "
            "WHEN status = 'complete' THEN ? ELSE coalesce(outcome, ?) END WHERE id = ?",
            (_now(), UNDONE, INTERRUPTED, batch_id),
        )
    # Files a crashed chunk set aside go back to items that still exist (pre-flight F6).
    ItemStore(conn, artifacts, recover=False).recover()
    items = files = 0
    while _has_items(conn, batch_id):
        n, f = _remove_chunk(conn, artifacts, audit, batch_id, actor)
        items += n
        files += f
    with write_tx(conn):
        conn.execute("DELETE FROM import_entry WHERE batch_id = ?", (batch_id,))
        cur = conn.execute(
            "UPDATE import_batch SET status = 'reverted', report = NULL, finished_at = ?, "
            "beat_at = ?, outcome = coalesce(outcome, ?) WHERE id = ? AND status = 'reverting'",
            (_now(), _now(), INTERRUPTED, batch_id),
        )
        if cur.rowcount != 1 and _row(conn, batch_id)["status"] != "reverted":
            raise ImportRunning(f"import {batch_id} stopped being reverted by this process")
    return RevertSummary(batch_id, items, files)


def _has_items(conn: sqlite3.Connection, batch_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM item WHERE import_batch_id = ? LIMIT 1", (batch_id,)
    ).fetchone()
    return row is not None


def recover_interrupted(
    conn: sqlite3.Connection, artifacts: ArtifactStore, audit: AuditLog, *, now: datetime
) -> list[str]:
    """Revert every interrupted batch, newest first, then sweep stray files an hour old.

    Returns the ids of the batches reverted. Recovery of set-aside files runs first and
    explicitly, under the write lock (pre-flight F6).
    """
    ItemStore(conn, artifacts, recover=False).recover()
    reverted: list[str] = []
    rows = conn.execute(
        "SELECT * FROM import_batch WHERE status IN ('running', 'verifying', 'reverting') "
        "ORDER BY started_at DESC, id DESC"
    ).fetchall()
    for row in rows:
        if batch_state(row, now) == "interrupted":
            revert_batch(
                conn, artifacts, audit, batch_id=row["id"], actor=Actor("owner", ACTOR), now=now
            )
            reverted.append(row["id"])
    sweep_unreferenced(conn, artifacts, older_than=SWEEP_AGE, now=now)
    return reverted


def sweep_unreferenced(
    conn: sqlite3.Connection, artifacts: ArtifactStore, *, older_than: timedelta, now: datetime
) -> int:
    """Delete artifact files no original references and leftover tmp/ files, each older than
    `older_than`; return how many. See ItemStore.sweep."""
    return ItemStore(conn, artifacts, recover=False).sweep(older_than=older_than, now=now)
