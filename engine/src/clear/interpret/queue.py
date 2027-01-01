"""Which item the worker reads next, and the queue of held items (owner decision D4).

Only a visible item (`_VISIBLE`: an item of an import that has not completed is skipped, STATE
item 7) of a permitted layer is ever chosen, and never one whose layer is 'locked': the worker
has no mount of the locked store at all, and this query is the second fence (FR-19.5, FR-11.4).

Items recorded before `interpret.from` are 'held' until the owner queues them; newer ones are
read newest first (NFR-1.4: a new capture comes before the backlog).
"""

import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from clear.db import write_tx
from clear.interpret.apply import current_readings, items_with_commitment_or_date
from clear.interpret.points import TOO_LONG
from clear.interpret.schemas import VOCABULARY
from clear.interpret.settings import READABLE_LAYERS, InterpretSettings
from clear.items import _VISIBLE  # the one rule for which items readers may see

# The waits after the first, second and third failed attempt that may succeed later.
BACKOFF = (timedelta(minutes=10), timedelta(hours=1), timedelta(hours=6))
MAX_ATTEMPTS = 3


def stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _layers(s: InterpretSettings) -> list[str]:
    """The layers a model may read now: permitted by the owner and readable at all."""
    return sorted(s.layers & READABLE_LAYERS)


def _marks(values: Collection[object]) -> str:
    return ",".join("?" * len(values))


def mark_new(holdings: sqlite3.Connection, s: InterpretSettings, now: datetime) -> list[str]:
    """Give every readable item without a state row one: 'held' if it was recorded before
    `interpret.from`, otherwise 'waiting'. Run at the start of each worker cycle, before any key,
    cap or catalog check (pre-flight F10), so the status counts held and waiting items even while
    reading is paused. One short write transaction; returns the items given a row."""
    layers = _layers(s)
    if not layers:
        return []
    with write_tx(holdings):
        rows = holdings.execute(
            "INSERT INTO interpret_state (item_id, status, updated_at) "  # noqa: S608
            "SELECT i.id, CASE WHEN i.recorded_at < ? THEN 'held' ELSE 'waiting' END, ? "
            f"FROM item i WHERE {_VISIBLE} AND i.layer IN ({_marks(layers)}) "
            "AND i.layer != 'locked' "
            "AND NOT EXISTS (SELECT 1 FROM interpret_state s WHERE s.item_id = i.id) "
            "RETURNING item_id",
            (s.interpret_from, stamp(now), *layers),
        ).fetchall()
    return [str(r[0]) for r in rows]


def next_item(
    holdings: sqlite3.Connection,
    s: InterpretSettings,
    now: datetime,
    *,
    exclude: Collection[str] = (),
) -> str | None:
    """The newest item due to be read, or None.

    Due: a visible item of a permitted layer, never 'locked', that is 'waiting' with no
    `next_try_at` or one that has come; or one with no state row yet, recorded at or after
    `interpret.from` (a 'waiting' row is created for it). `exclude`: items already tried in
    this cycle, so no item is taken twice in one cycle (pre-flight F5)."""
    layers = _layers(s)
    if not layers:
        return None
    skip = list(exclude)
    row = holdings.execute(
        "SELECT i.id, st.item_id AS has_row FROM item i "  # noqa: S608
        "LEFT JOIN interpret_state st ON st.item_id = i.id "
        f"WHERE {_VISIBLE} AND i.layer IN ({_marks(layers)}) AND i.layer != 'locked' "
        "AND ((st.item_id IS NULL AND i.recorded_at >= ?) "
        "OR (st.status = 'waiting' AND (st.next_try_at IS NULL OR st.next_try_at <= ?))) "
        f"AND i.id NOT IN ({_marks(skip)}) "
        "ORDER BY i.recorded_at DESC, i.id DESC LIMIT 1",
        (*layers, s.interpret_from, stamp(now), *skip),
    ).fetchone()
    if row is None:
        return None
    item_id = str(row["id"])
    if row["has_row"] is None:
        with write_tx(holdings):
            holdings.execute(
                "INSERT OR IGNORE INTO interpret_state (item_id, status, updated_at) "
                "SELECT id, 'waiting', ? FROM item WHERE id = ?",
                (stamp(now), item_id),
            )
    return item_id


def queue_held(holdings: sqlite3.Connection, *, batch_id: str | None, all_held: bool) -> int:
    """Move held items to 'waiting': those of one import batch, or every one. Returns how many.

    The owner's choice (D4): reading the backlog spends money, so it starts only when asked."""
    if all_held == (batch_id is not None):
        raise ValueError("queue either the held items of one import batch or every held item")
    sql = (
        "UPDATE interpret_state SET status = 'waiting', attempts = 0, next_try_at = NULL, "
        "reason = NULL, wait_for_settings = 0, version = version + 1, updated_at = ? "
        "WHERE status = 'held'"
    )
    args: list[str] = [stamp(datetime.now(UTC))]
    if batch_id is not None:
        sql += " AND item_id IN (SELECT id FROM item WHERE import_batch_id = ?)"
        args.append(batch_id)
    with write_tx(holdings):
        return holdings.execute(sql, args).rowcount


def reinterpret(holdings: sqlite3.Connection, item_id: str) -> bool:
    """The owner's choice to interpret an item again from its kept original (FR-3.5, FR-19.9):
    it waits, with no attempts, to be read anew (step 'read', pre-flight F8). Its current
    interpretation stays until a new one applies; the worker supersedes it then, in the same
    transaction. False if the item is not a visible, unlocked holdings item."""
    now = stamp(datetime.now(UTC))
    with write_tx(holdings):
        found = holdings.execute(
            f"SELECT 1 FROM item i WHERE i.id = ? AND {_VISIBLE} AND i.layer != 'locked'",  # noqa: S608
            (item_id,),
        ).fetchone()
        if found is None:
            return False
        holdings.execute(
            "INSERT INTO interpret_state (item_id, status, step, attempts, updated_at) "
            "VALUES (?, 'waiting', 'read', 0, ?) ON CONFLICT (item_id) DO UPDATE SET "
            "status = 'waiting', step = 'read', attempts = 0, next_try_at = NULL, reason = NULL, "
            "wait_for_settings = 0, version = version + 1, updated_at = excluded.updated_at",
            (item_id, now),
        )
    return True


@dataclass(frozen=True)
class Retryable:
    """The items that have no interpretation from their latest pass and may be read again, and
    the ones left out because sending them again cannot help."""

    item_ids: tuple[str, ...]
    skipped_at_largest_budget: tuple[str, ...]


# Failed, or done with a rejected proposal; `_latest_pass_applied` then judges the done ones.
_FAILED_WHERE = (
    "(st.status = 'failed' OR (st.status = 'done' "
    "AND EXISTS (SELECT 1 FROM proposal r WHERE r.item_id = i.id AND r.status = 'rejected')))"
)


def _latest_pass_applied(holdings: sqlite3.Connection, item_id: str) -> bool:
    """Whether the item's latest pass applied any of its proposals (Phase 4 review I1).

    A pass proposes once per chunk of each source, so it is judged as a whole, whatever the
    order of its chunks. A pass over readings records all of them before its first proposal:
    its readings are those recorded after the last proposal older than its newest reading. A
    pass over the original text derives from chunk 0: it is the run of original-text
    proposals back to the latest chunk 0. Read only."""
    props = holdings.execute(
        "SELECT p.status, p.chunk, p.reading_id, p.created_at FROM proposal p "
        "WHERE p.item_id = ? ORDER BY p.created_at, p.id",
        (item_id,),
    ).fetchall()
    if not props:
        return False
    if props[-1]["reading_id"] is None:
        for p in reversed(props):
            if p["reading_id"] is not None:
                break
            if p["status"] == "applied":
                return True
            if p["chunk"] == 0:
                break
        return False
    # Only a later pass that applied supersedes readings, so the latest pass's are current.
    readings = current_readings(holdings, item_id)
    newest = max(
        (str(r["created_at"]) for r in readings if str(r["created_at"]) <= props[-1]["created_at"]),
        default="",
    )
    before = max((str(p["created_at"]) for p in props if str(p["created_at"]) < newest), default="")
    batch = {str(r["id"]) for r in readings if before < str(r["created_at"]) <= newest}
    return any(p["status"] == "applied" and p["reading_id"] in batch for p in props)


def select_failed(holdings: sqlite3.Connection, s: InterpretSettings) -> Retryable:
    """Items whose latest pass left them with no interpretation: failed, or rejected only.

    Visible, of a permitted layer, never 'locked'. A scan cut short at its largest budget
    (failed with exactly the TOO_LONG reason, 0.3.4) is listed, not queued: sending it again
    cannot help. A done item whose notes merely mention it (SCAN_SKIPPED) is not (review I2).
    Read only."""
    layers = _layers(s)
    if not layers:
        return Retryable((), ())
    rows = holdings.execute(
        "SELECT i.id, st.status, st.reason FROM item i "  # noqa: S608
        "JOIN interpret_state st ON st.item_id = i.id "
        f"WHERE {_VISIBLE} AND i.layer IN ({_marks(layers)}) AND i.layer != 'locked' "
        f"AND {_FAILED_WHERE} ORDER BY i.recorded_at DESC, i.id DESC",
        layers,
    ).fetchall()
    retry: list[str] = []
    skipped: list[str] = []
    for r in rows:
        item_id = str(r["id"])
        if r["status"] == "failed":
            (skipped if r["reason"] == TOO_LONG else retry).append(item_id)
        elif not _latest_pass_applied(holdings, item_id):
            retry.append(item_id)
    return Retryable(tuple(retry), tuple(skipped))


def queue_failed(holdings: sqlite3.Connection, s: InterpretSettings) -> int:
    """Queue the retryable items as `reinterpret` does: waiting, step 'read', no attempts. Their
    earlier interpretation, if any, is superseded only when a new one applies. Spends nothing."""
    now = stamp(datetime.now(UTC))
    with write_tx(holdings):
        ids = select_failed(holdings, s).item_ids
        for item_id in ids:
            holdings.execute(
                "UPDATE interpret_state SET status = 'waiting', step = 'read', attempts = 0, "
                "next_try_at = NULL, reason = NULL, wait_for_settings = 0, "
                "version = version + 1, updated_at = ? WHERE item_id = ?",
                (now, item_id),
            )
    return len(ids)


def try_waiting_now(holdings: sqlite3.Connection) -> int:
    """Run after the owner saves the settings: the items waiting a day for a setting (a point
    switched off, a model the account refuses) may be tried at once, so a model changed or a
    point switched back on is tried without waiting out the day (Task 7). A provider's backoff
    (rate limited, unavailable, Retry-After) is never cut short (Task 9 review M2)."""
    with write_tx(holdings):
        return holdings.execute(
            "UPDATE interpret_state SET next_try_at = NULL, wait_for_settings = 0, "
            "version = version + 1, updated_at = ? "
            "WHERE status = 'waiting' AND wait_for_settings = 1 AND next_try_at IS NOT NULL",
            (stamp(datetime.now(UTC)),),
        ).rowcount


def select_for_actions(holdings: sqlite3.Connection, s: InterpretSettings) -> tuple[str, ...]:
    """The items whose next actions could be proposed now (Phase 5, D1), newest first: visible,
    of a permitted layer, never 'locked', with no risk flag (FR-16.8), interpreted ('done'),
    with a current commitment or date fact, and no applied proposal of the current vocabulary
    (derive/2) yet. Read only."""
    layers = _layers(s)
    if not layers:
        return ()
    rows = holdings.execute(
        "SELECT i.id FROM item i JOIN interpret_state st ON st.item_id = i.id "  # noqa: S608
        f"WHERE {_VISIBLE} AND i.layer IN ({_marks(layers)}) AND i.layer != 'locked' "
        "AND st.status = 'done' "
        "AND NOT EXISTS (SELECT 1 FROM item_flag f WHERE f.item_id = i.id AND f.kind = 'risk') "
        "AND NOT EXISTS (SELECT 1 FROM proposal p WHERE p.item_id = i.id "
        "AND p.status = 'applied' AND p.vocabulary = ?) "
        "ORDER BY i.recorded_at DESC, i.id DESC",
        (*layers, VOCABULARY),
    ).fetchall()
    promised = items_with_commitment_or_date(holdings)
    return tuple(str(r[0]) for r in rows if str(r[0]) in promised)


def queue_for_actions(holdings: sqlite3.Connection, s: InterpretSettings) -> int:
    """Queue the items `select_for_actions` picks to be derived again from what they already
    hold: waiting, step 'derive' (pre-flight F8: their current readings are reused, so no photo,
    recording or scan is sent again), no attempts. Their interpretation is superseded only when
    the new proposal applies, and their facts are derived again with it. Spends nothing."""
    now = stamp(datetime.now(UTC))
    with write_tx(holdings):
        ids = select_for_actions(holdings, s)
        for item_id in ids:
            holdings.execute(
                "UPDATE interpret_state SET status = 'waiting', step = 'derive', attempts = 0, "
                "next_try_at = NULL, reason = NULL, wait_for_settings = 0, "
                "version = version + 1, updated_at = ? WHERE item_id = ?",
                (now, item_id),
            )
    return len(ids)
