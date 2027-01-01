"""The worker builds index.db from holdings: words, facts, meaning entries, the working set.

index.db is derived (FR-13.2): every row records the base version it was made from (FR-13.4),
and `rebuild` empties it for the next cycles to fill again. It holds no text: passages are
offsets, the word tables are contentless. Read paths never trust it: every hit is re-checked
against base before it is shown or sent (FR-13.3, Review Focus 1).

Each cycle (`index_cycle`): items gone from base are forgotten; up to INDEX_BATCH_ITEMS items
whose base version is new or changed get their rows rewritten, one write transaction per item
(per INDEX_TX_PASSAGES passages for a long one); then up to EMBED_BATCH 'wanted' passages are
embedded through the embed point, with no transaction open during the call. A pause (no key,
cap, refused, a wrong vector size) stops meaning entries only; words never wait for it.

Locked items are never selected: the layer filter is own and external, and `layer != 'locked'`
again as a second fence (Phase 3). Nothing here writes content anywhere but index.db's tokens:
reports, marks and errors hold counts, ids and fixed sentences only.
"""

import json
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Literal

from clear.audit import AuditLog
from clear.db import write_tx
from clear.interpret import points
from clear.interpret.apply import current_facts, current_readings
from clear.interpret.openrouter import ModelError, OpenRouter
from clear.interpret.settings import InterpretSettings
from clear.items import _VISIBLE
from clear.search import entities, vectors
from clear.search.passages import cut, passage_text, source_text, text_digest, version_of
from clear.search.words import INDEXED_LAYERS, drift_past_share, fold, fts_drift

EMBED_BATCH = 64
INDEX_BATCH_ITEMS = 50
WORKING_SET_DAYS = 365
DATED_FROM_DAYS = 30
INDEX_TX_PASSAGES = 200  # no index.db transaction holds more passages than this

# index_mark names
M_SINCE, M_DAILY, M_WORKING, M_RELEASED, M_PAUSE, M_EMBED_FROM = (
    "since",  # the newest change the index has taken
    "daily_check",  # the UTC date of the last daily check
    "working_set",  # the UTC date the working set was last recomputed for every item
    "held_released",  # the owner queued the held meaning entries (D3): later ones are wanted
    "vector_pause",  # why meaning entries are paused, for the model, until when (JSON)
    "embed_from",  # search.embed_from as the cycle last read it, for the daily check
)
# The embed model every meaning entry in the table was made with (Phase 4 Task 3, controller
# ruling 2). Vectors of two models are never mixed: while it differs from the model now set,
# no new entry is made, Ask searches by words only, and the status asks for `index rebuild`.
M_EMBED_MODEL = "embed_model"
# Set once every indexed item's people and places were grouped (Phase 4 Task 5). An index made
# before the entity tables has none: the next cycle groups them all, without re-indexing words.
M_ENTITIES = entities.GROUPED_MARK

CATCHING_UP_WORDS = "Search is still catching up with recent changes"
CATCHING_UP_MEANING = "meaning entries are still being made"
EMBED_OFF = "the embed point is switched off"
NO_LAYER = "no layer may be sent to a model"
LAYER_OFF = "the rest are of a layer that may not be sent to a model"
MODEL_CHANGED = (
    "the meaning entries were made by another embedding model; run index rebuild to make "
    "them again with the one now set"
)

# How long a failed embedding waits before it is tried again. Pauses that send nothing and
# write no row (no key, cap, key refused) are checked again every cycle.
_RETRY: dict[str, timedelta | None] = {
    "no_key": None,
    "cap_reached": None,
    "key_invalid": None,
    "disabled": None,
    "out_of_credit": timedelta(hours=1),
    "refused": timedelta(days=1),
    "bad_request": timedelta(days=1),
}
_RETRY_OTHER = timedelta(minutes=15)

# The original's text digest per item id. An original never changes (DR-1, a trigger) and an
# id is never reused, so the digest is read once per process, not every cycle.
_TEXT_DIGESTS: dict[str, str] = {}


@dataclass(frozen=True)
class IndexReport:
    items: int
    passages: int
    vectors: int
    removed: int
    cost_usd: float
    paused: str | None


@dataclass(frozen=True)
class CheckReport:
    orphans_removed: int
    versions_fixed: int
    missing_added: int
    words_recreated: bool = False


@dataclass(frozen=True)
class IndexStatus:
    state: Literal["up_to_date", "catching_up", "meaning_held", "words_only"]
    reason: str | None


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# --- marks -------------------------------------------------------------------------------------


def _mark(index: sqlite3.Connection, name: str) -> str | None:
    row = index.execute("SELECT value FROM index_mark WHERE name = ?", (name,)).fetchone()
    return None if row is None else str(row[0])


def _set_mark(index: sqlite3.Connection, name: str, value: str | None) -> None:
    """Set or clear a mark. The caller holds write_tx."""
    if value is None:
        index.execute("DELETE FROM index_mark WHERE name = ?", (name,))
    else:
        index.execute(
            "INSERT INTO index_mark (name, value) VALUES (?, ?) "
            "ON CONFLICT (name) DO UPDATE SET value = excluded.value",
            (name, value),
        )


def _pause(index: sqlite3.Connection) -> dict[str, str | None] | None:
    raw = _mark(index, M_PAUSE)
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) and isinstance(value.get("reason"), str) else None


def _set_pause(
    index: sqlite3.Connection, reason: str | None, *, model: str = "", until: str | None = None
) -> None:
    value = (
        None
        if reason is None
        else json.dumps({"reason": reason, "model": model, "until": until}, sort_keys=True)
    )
    if value != _mark(index, M_PAUSE):
        with write_tx(index):
            _set_mark(index, M_PAUSE, value)


def stored_embed_model(index: sqlite3.Connection) -> str | None:
    """The model the meaning entries were made with; None before the first one."""
    return _mark(index, M_EMBED_MODEL)


def _has_entries(index: sqlite3.Connection) -> bool:
    row = index.execute("SELECT 1 FROM passage WHERE vector = 'done' LIMIT 1").fetchone()
    return row is not None


def model_mismatch(index: sqlite3.Connection, model: str) -> bool:
    """True while meaning entries made with another model are in the index: they must not be
    compared with vectors of `model`, nor joined by new ones (controller ruling 2). An index
    with no entry left takes the new model at its next entry."""
    stored = stored_embed_model(index)
    return stored is not None and stored != model and _has_entries(index)


# --- what base holds ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Base:
    item_id: str
    layer: str
    captured_at: str
    recorded_at: str
    changed_at: str
    version: str


def _original_key(holdings: sqlite3.Connection, item_id: str, digest: str | None) -> str:
    if digest is not None:
        return digest
    cached = _TEXT_DIGESTS.get(item_id)
    if cached is None:
        row = holdings.execute("SELECT text FROM original WHERE item_id = ?", (item_id,)).fetchone()
        cached = text_digest(row[0] if row is not None and row[0] is not None else "")
        _TEXT_DIGESTS[item_id] = cached
    return cached


def _applied(holdings: sqlite3.Connection, item_id: str) -> list[str]:
    return [
        r[0]
        for r in holdings.execute(
            "SELECT id FROM proposal WHERE item_id = ? AND status = 'applied'", (item_id,)
        )
    ]


def _scan(holdings: sqlite3.Connection) -> dict[str, _Base]:
    """Every visible own or external item with its current base version."""
    rows = holdings.execute(
        "SELECT i.id, i.layer, i.captured_at, i.recorded_at, o.artifact_digest, "  # noqa: S608
        "st.updated_at FROM item i JOIN original o ON o.item_id = i.id "
        "LEFT JOIN interpret_state st ON st.item_id = i.id "
        f"WHERE i.layer IN ('own', 'external') AND i.layer != 'locked' AND {_VISIBLE}"
    ).fetchall()
    out: dict[str, _Base] = {}
    for r in rows:
        item_id = r[0]
        version = version_of(
            r[1],
            _original_key(holdings, item_id, r[4]),
            [x["id"] for x in current_readings(holdings, item_id)],
            _applied(holdings, item_id),
        )
        out[item_id] = _Base(item_id, r[1], r[2], r[3], max(r[3], r[5] or ""), version)
    return out


def _indexed(index: sqlite3.Connection) -> dict[str, str]:
    return {r[0]: r[1] for r in index.execute("SELECT item_id, base_version FROM indexed_item")}


def _risky(holdings: sqlite3.Connection, item_id: str) -> bool:
    return (
        holdings.execute(
            "SELECT 1 FROM item_flag WHERE item_id = ? AND kind = 'risk' LIMIT 1", (item_id,)
        ).fetchone()
        is not None
    )


def _live(captured_at: str, facts: list[sqlite3.Row], now: datetime) -> bool:
    """The working set (plan addition 5, FR-13.7): captured within WORKING_SET_DAYS, or holding
    a date fact from DATED_FROM_DAYS ago onward. A fixed rule: no setting, no attention."""
    if captured_at >= _stamp(now - timedelta(days=WORKING_SET_DAYS)):
        return True
    since = (now.astimezone(UTC).date() - timedelta(days=DATED_FROM_DAYS)).isoformat()
    return any(f["type"] == "date" and f["iso_date"] and f["iso_date"] >= since for f in facts)


# --- writing and forgetting one item ----------------------------------------------------------


def _drop_passages(index: sqlite3.Connection, ids: list[int]) -> None:
    for pid in ids:
        index.execute("DELETE FROM passage_words WHERE rowid = ?", (pid,))
        index.execute("DELETE FROM passage_grams WHERE rowid = ?", (pid,))
        index.execute("DELETE FROM passage WHERE id = ?", (pid,))
    if ids and vectors.has_table(index):
        vectors.drop(index, ids)


def _drop_facts(index: sqlite3.Connection, ids: list[int]) -> None:
    for fid in ids:
        index.execute("DELETE FROM fact_words WHERE rowid = ?", (fid,))
        index.execute("DELETE FROM fact_entry WHERE id = ?", (fid,))


def _forget_rows(index: sqlite3.Connection, item_id: str, *, groups: bool = True) -> int:
    """The item's rows go. With `groups` its people and places go too; `_index_item` passes
    False and groups the item again in the same transaction, so a kept name keeps its id."""
    pids = [r[0] for r in index.execute("SELECT id FROM passage WHERE item_id = ?", (item_id,))]
    fids = [r[0] for r in index.execute("SELECT id FROM fact_entry WHERE item_id = ?", (item_id,))]
    _drop_passages(index, pids)
    _drop_facts(index, fids)
    gone = index.execute("DELETE FROM indexed_item WHERE item_id = ?", (item_id,)).rowcount
    grouped = entities.forget_entities(index, item_id) if groups else 0
    return len(pids) + len(fids) + gone + grouped


_WORD_TABLES = ("passage_words", "passage_grams", "fact_words")


def word_drift(index: sqlite3.Connection) -> dict[str, tuple[int, int]]:
    """(deleted, live) rows bm25 counts in each word table (`words.fts_drift`)."""
    return {table: fts_drift(index, table) for table in _WORD_TABLES}


def _next(table: str) -> str:
    return f"{table}_next"


def _create_like(index: sqlite3.Connection, table: str, name: str) -> None:
    """CREATE `name` as `table` is made, from its own schema text (tokenizer and options)."""
    sql = str(
        index.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()[0]
    )
    using = sql.upper().index(" USING ")
    index.execute(f"CREATE VIRTUAL TABLE {name}{sql[using:]}")


def _drop_next(index: sqlite3.Connection) -> None:
    """Drop the half-made tables of a re-create that stopped. The caller holds write_tx."""
    for table in _WORD_TABLES:
        index.execute(f"DROP TABLE IF EXISTS {_next(table)}")


def _word_rows(
    holdings: sqlite3.Connection, index: sqlite3.Connection
) -> Iterator[tuple[str, int, str]]:
    """(table, row id, folded text) of every words row, cut from base as `_index_item` cuts it,
    one at a time: the text is never all in memory. A row whose text is gone from base is left
    out; the next cycle forgets its item."""
    texts: dict[tuple[str, str, str | None], str | None] = {}
    for p in index.execute(
        "SELECT id, item_id, source, reading_id, start, end FROM passage ORDER BY item_id, id"
    ).fetchall():
        key = (p[1], p[2], p[3])
        if key not in texts:
            texts = {key: source_text(holdings, *key)}  # one source's text at a time
        text = texts[key]
        if text is not None and 0 <= p[4] < p[5] <= len(text):
            folded = fold(text[p[4] : p[5]])
            yield "passage_words", p[0], folded
            yield "passage_grams", p[0], folded
    facts: dict[str, dict[str, sqlite3.Row]] = {}
    for f in index.execute(
        "SELECT id, item_id, fact_id FROM fact_entry ORDER BY item_id, id"
    ).fetchall():
        if f[1] not in facts:
            facts = {f[1]: {x["id"]: x for x in current_facts(holdings, f[1])}}
        fact = facts[f[1]].get(f[2])
        if fact is not None:
            yield "fact_words", f[0], fold(_fact_words(fact))


def recreate_words(
    holdings: sqlite3.Connection,
    index: sqlite3.Connection,
    *,
    batch: int = INDEX_TX_PASSAGES,
    between: Callable[[], None] | None = None,
) -> int:
    """Make the word tables again from base, so bm25 counts no deleted row; returns the rows.

    A contentless-delete table never lowers its row and token totals on DELETE, and neither
    'optimize' nor 'merge' does; 'rebuild' is refused for a contentless table (sqlite.org/
    fts5.html 6.12, checked on SQLite 3.46.1). The worker re-indexes an item by delete and
    add, so a long-used index ranks unlike a fresh build (Task 6). A new table starts again.

    New tables are filled beside the old ones, `batch` rows per transaction (`between` runs
    after each), so search keeps reading the old ones and the askline's /forget waits for one
    batch at most. Then, in one short transaction, rows forgotten meanwhile leave the new
    tables, the old ones are dropped (secure_delete zeroes their pages, so deleted tokens leave
    the file) and the new ones take their names. A new table holds no tombstone, so it needs
    no 'optimize' unless rows were forgotten during the fill. Readers see the old tables or
    the new, never a half. Run by the worker only, outside any transaction, never beside a
    cycle."""
    with write_tx(index):
        _drop_next(index)
        for table in _WORD_TABLES:
            _create_like(index, table, _next(table))
    rows = 0
    for chunk in batched(_word_rows(holdings, index), max(1, batch), strict=False):
        with write_tx(index):
            for table, rowid, text in chunk:
                index.execute(
                    f"INSERT INTO {_next(table)} (rowid, text) VALUES (?, ?)",  # noqa: S608
                    (rowid, text),
                )
        rows += len(chunk)
        if between is not None:
            between()
    with write_tx(index):
        kept = {
            "passage": {r[0] for r in index.execute("SELECT id FROM passage")},
            "fact_entry": {r[0] for r in index.execute("SELECT id FROM fact_entry")},
        }
        for table in _WORD_TABLES:
            owner = "fact_entry" if table == "fact_words" else "passage"
            stray = [
                r[0]
                for r in index.execute(f"SELECT rowid FROM {_next(table)}")  # noqa: S608
                if r[0] not in kept[owner]
            ]
            for rowid in stray:
                index.execute(f"DELETE FROM {_next(table)} WHERE rowid = ?", (rowid,))  # noqa: S608
            if stray:
                index.execute(
                    f"INSERT INTO {_next(table)} ({_next(table)}) VALUES ('optimize')"  # noqa: S608
                )
            index.execute(f"DROP TABLE {table}")
            index.execute(f"ALTER TABLE {_next(table)} RENAME TO {table}")
    return rows


def purge_words(index: sqlite3.Connection) -> None:
    """Merge every words table into one b-tree, so deleted rows' tokens leave the file.

    A DELETE on a contentless-delete FTS5 table only attaches a tombstone; the tokens stay
    until their b-tree is merged (sqlite.org/fts5.html, 'deletemerge'), and 'optimize' merges
    them all. secure_delete, on for this store, then zeroes the freed pages (review I3). One
    statement per table, in its own write_tx: run after a forget, never inside a batch."""
    with write_tx(index):
        for table in _WORD_TABLES:
            index.execute(f"INSERT INTO {table} ({table}) VALUES ('optimize')")  # noqa: S608


def forget(index: sqlite3.Connection, item_id: str, *, purge: bool = True) -> int:
    """Remove every row of the item (passages, words, fragments, facts, meaning entries, its
    working-set row); returns how many rows went. In the caller's write_tx, or its own; then,
    if `purge` and not in the caller's transaction, its tokens are merged out of the file
    (callers forgetting many items purge once, after the last)."""
    if index.in_transaction:
        return _forget_rows(index, item_id)
    with write_tx(index):
        n = _forget_rows(index, item_id)
    if purge and n:
        purge_words(index)
    return n


def _fact_words(f: sqlite3.Row) -> str:
    amount = " ".join(x for x in (f["amount"], f["currency"]) if x)
    return " ".join(x for x in (f["value"], f["iso_date"], amount) if x)


@dataclass(frozen=True)
class _Cut:
    source: str
    reading_id: str | None
    start: int
    end: int
    text: str


def _cuts(original: str | None, readings: list[sqlite3.Row]) -> list[_Cut]:
    out: list[_Cut] = []
    sources: list[tuple[str, str | None, str]] = []
    if original is not None:
        sources.append(("original", None, original))
    sources += [("reading", r["id"], r["text"]) for r in readings]
    for source, reading_id, text in sources:
        for start, end in cut(text):
            piece = text[start:end]
            if piece.strip():
                out.append(_Cut(source, reading_id, start, end, piece))
    return out


def _vector_state(risk: bool, recorded_at: str, embed_from: str | None, released: bool) -> str:
    if risk:
        return "skipped"  # FR-16.8 carry: a risk disclosure is never sent to a model
    if released or (embed_from is not None and recorded_at >= embed_from):
        return "wanted"
    return "held"  # recorded before meaning entries began: waits for the owner (D3)


def _index_item(
    holdings: sqlite3.Connection,
    index: sqlite3.Connection,
    base: _Base,
    embed_from: str | None,
    now: datetime,
) -> int:
    """Rewrite one item's rows from base; returns its passage count. A meaning entry already
    made for the same text (same source, reading and offsets) is kept, not bought again."""
    row = holdings.execute(
        "SELECT o.text, o.artifact_digest FROM item i JOIN original o ON o.item_id = i.id "
        "WHERE i.id = ? AND i.layer IN ('own', 'external') AND i.layer != 'locked'",
        (base.item_id,),
    ).fetchone()
    if row is None:
        return 0
    readings = current_readings(holdings, base.item_id)
    facts = current_facts(holdings, base.item_id)
    risk = _risky(holdings, base.item_id)
    version = version_of(
        base.layer,
        _original_key(holdings, base.item_id, row[1]),
        [r["id"] for r in readings],
        _applied(holdings, base.item_id),
    )
    live = _live(base.captured_at, facts, now)
    released = _mark(index, M_RELEASED) is not None
    state = _vector_state(risk, base.recorded_at, embed_from, released)
    cuts = _cuts(row[0], readings)
    kept: dict[tuple[str, str | None, int, int], bytes] = {}
    if not risk and vectors.has_table(index):
        for p in index.execute(
            "SELECT id, source, reading_id, start, end FROM passage "
            "WHERE item_id = ? AND vector = 'done'",
            (base.item_id,),
        ).fetchall():
            blob = vectors.raw(index, p[0])
            if blob is not None:
                kept[(p[1], p[2], p[3], p[4])] = blob
    groups = [cuts[i : i + INDEX_TX_PASSAGES] for i in range(0, len(cuts), INDEX_TX_PASSAGES)]
    groups = groups or [[]]
    for n, group in enumerate(groups):
        with write_tx(index):
            if n == 0:
                _forget_rows(index, base.item_id, groups=False)
                entities.refresh_entities(index, holdings, base.item_id)
                for f in facts:
                    cur = index.execute(
                        "INSERT INTO fact_entry (item_id, fact_id, layer, base_version) "
                        "VALUES (?, ?, ?, ?)",
                        (base.item_id, f["id"], base.layer, version),
                    )
                    index.execute(
                        "INSERT INTO fact_words (rowid, text) VALUES (?, ?)",
                        (cur.lastrowid, fold(_fact_words(f))),
                    )
            for c in group:
                blob = kept.get((c.source, c.reading_id, c.start, c.end))
                cur = index.execute(
                    "INSERT INTO passage (item_id, layer, source, reading_id, start, end, "
                    "base_version, vector) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        base.item_id,
                        base.layer,
                        c.source,
                        c.reading_id,
                        c.start,
                        c.end,
                        version,
                        "done" if blob is not None else state,
                    ),
                )
                pid = int(cur.lastrowid or 0)
                folded = fold(c.text)
                index.execute(
                    "INSERT INTO passage_words (rowid, text) VALUES (?, ?)", (pid, folded)
                )
                index.execute(
                    "INSERT INTO passage_grams (rowid, text) VALUES (?, ?)", (pid, folded)
                )
                if blob is not None:
                    vectors.put_raw(index, pid, blob, base.layer, live)
            if n == len(groups) - 1:
                index.execute(
                    "INSERT INTO indexed_item (item_id, layer, base_version, captured_at, live, "
                    "risk, indexed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        base.item_id,
                        base.layer,
                        version,
                        base.captured_at,
                        int(live),
                        int(risk),
                        _stamp(now),
                    ),
                )
    return len(cuts)


# --- meaning entries ---------------------------------------------------------------------------


def _embed_batch(
    holdings: sqlite3.Connection,
    index: sqlite3.Connection,
    or_: OpenRouter,
    s: InterpretSettings,
    now: datetime,
) -> tuple[int, str | None]:
    """Embed up to EMBED_BATCH wanted passages; returns (vectors made, pause reason)."""
    ps = s.points["embed"]
    if not ps.enabled:
        _set_pause(index, EMBED_OFF, model=ps.model)
        return 0, EMBED_OFF
    layers = sorted(set(s.layers) & set(INDEXED_LAYERS))
    pause = _pause(index)
    if pause is not None and pause.get("model") == ps.model:
        until = pause.get("until")
        if until is not None and until > _stamp(now):
            return 0, pause["reason"]
    if not layers:
        _set_pause(index, NO_LAYER, model=ps.model)
        return 0, NO_LAYER
    if model_mismatch(index, ps.model):
        _set_pause(index, MODEL_CHANGED, model=ps.model)
        return 0, MODEL_CHANGED
    marks = ",".join("?" for _ in layers)
    rows = index.execute(
        "SELECT id, item_id, layer, source, reading_id, start, end, base_version "  # noqa: S608
        f"FROM passage WHERE vector = 'wanted' AND layer IN ({marks}) ORDER BY id LIMIT ?",
        (*layers, EMBED_BATCH),
    ).fetchall()
    if not rows:
        other = index.execute("SELECT 1 FROM passage WHERE vector = 'wanted' LIMIT 1").fetchone()
        reason = LAYER_OFF if other is not None else None
        _set_pause(index, reason, model=ps.model)
        return 0, reason
    # Checked against base again just before sending: a sign of risk raised since, an item gone
    # or changed. Such passages are not sent; the next words pass rewrites a changed item.
    current: dict[str, str | None] = {}
    risky: list[int] = []
    batch: list[tuple[sqlite3.Row, str]] = []
    flagged: set[str] = set()
    for r in rows:
        item_id = r["item_id"]
        if item_id not in current:
            found = _scan_one(holdings, item_id)
            current[item_id] = None if found is None else found.version
            if found is not None and _risky(holdings, item_id):
                flagged.add(item_id)
        if item_id in flagged:
            risky.append(r["id"])
            continue
        if current[item_id] != r["base_version"]:
            continue
        text = passage_text(holdings, item_id, r["source"], r["reading_id"], r["start"], r["end"])
        if text is not None:
            batch.append((r, text))
    if risky:
        with write_tx(index):
            for pid in risky:
                index.execute("UPDATE passage SET vector = 'skipped' WHERE id = ?", (pid,))
    if not batch:
        return 0, None
    owners = {r["item_id"] for r, _ in batch}
    try:
        made = points.embed(
            or_,
            texts=[t for _, t in batch],
            item_id=next(iter(owners)) if len(owners) == 1 else None,
        )
    except ModelError as e:
        wait = _RETRY.get(e.kind, _RETRY_OTHER)
        if e.retry_after_s is not None and wait is not None:
            wait = max(wait, timedelta(seconds=e.retry_after_s))
        reason = str(e)
        _set_pause(
            index, reason, model=ps.model, until=None if wait is None else _stamp(now + wait)
        )
        return 0, reason
    done = 0
    with write_tx(index):
        if model_mismatch(index, ps.model):  # changed while the call ran: keep nothing
            return 0, MODEL_CHANGED
        if stored_embed_model(index) != ps.model:
            _set_mark(index, M_EMBED_MODEL, ps.model)
        for (r, _), vector in zip(batch, made, strict=True):
            still = index.execute(
                "SELECT p.vector, p.base_version, ii.live FROM passage p "
                "LEFT JOIN indexed_item ii ON ii.item_id = p.item_id WHERE p.id = ?",
                (r["id"],),
            ).fetchone()
            if still is None or still[0] != "wanted" or still[1] != r["base_version"]:
                continue
            vectors.put(index, r["id"], vector, r["layer"], bool(still[2]))
            index.execute("UPDATE passage SET vector = 'done' WHERE id = ?", (r["id"],))
            done += 1
        _set_mark(index, M_PAUSE, None)
    return done, None


def _scan_one(holdings: sqlite3.Connection, item_id: str) -> _Base | None:
    row = holdings.execute(
        "SELECT i.id, i.layer, i.captured_at, i.recorded_at, o.artifact_digest "  # noqa: S608
        "FROM item i JOIN original o ON o.item_id = i.id "
        f"WHERE i.id = ? AND i.layer IN ('own', 'external') AND i.layer != 'locked' "
        f"AND {_VISIBLE}",
        (item_id,),
    ).fetchone()
    if row is None:
        return None
    version = version_of(
        row[1],
        _original_key(holdings, item_id, row[4]),
        [x["id"] for x in current_readings(holdings, item_id)],
        _applied(holdings, item_id),
    )
    return _Base(item_id, row[1], row[2], row[3], row[3], version)


# --- the cycle ---------------------------------------------------------------------------------


def _embed_cost(ops: sqlite3.Connection, after: int) -> float:
    return float(
        ops.execute(
            "SELECT coalesce(sum(cost_usd), 0.0) FROM model_call "
            "WHERE rowid > ? AND point = 'embed'",
            (after,),
        ).fetchone()[0]
    )


def index_cycle(
    holdings: sqlite3.Connection,
    index: sqlite3.Connection,
    ops: sqlite3.Connection,
    audit: AuditLog,
    or_: OpenRouter | None,
    s: InterpretSettings,
    now: datetime,
) -> IndexReport:
    """One batch: forget items gone from base, rewrite up to INDEX_BATCH_ITEMS new or changed
    items (newest change first), then embed one batch of wanted passages (or_ None: words
    only). `audit` is the worker's log, which `or_` writes the embed line to."""
    del audit  # the embed audit line is written by `or_` (OpenRouter's own AuditLog)
    calls_before = int(ops.execute("SELECT coalesce(max(rowid), 0) FROM model_call").fetchone()[0])
    if s.embed_from is not None and _mark(index, M_EMBED_FROM) != s.embed_from:
        with write_tx(index):
            _set_mark(index, M_EMBED_FROM, s.embed_from)
    bases = _scan(holdings)
    indexed = _indexed(index)
    removed = 0
    for item_id in sorted(set(indexed) - set(bases)):
        forget(index, item_id, purge=False)
        removed += 1
    if removed:
        purge_words(index)
    if _mark(index, M_ENTITIES) is None:
        regroup_all(holdings, index)
    changed = sorted(
        (b for b in bases.values() if indexed.get(b.item_id) != b.version),
        key=lambda b: (b.changed_at, b.item_id),
        reverse=True,
    )[:INDEX_BATCH_ITEMS]
    passages = 0
    for b in changed:
        passages += _index_item(holdings, index, b, s.embed_from, now)
    if changed:
        newest = max(b.changed_at for b in changed)
        since = _mark(index, M_SINCE)
        if since is None or newest > since:
            with write_tx(index):
                _set_mark(index, M_SINCE, newest)
    made, paused = 0, None
    if or_ is not None:
        made, paused = _embed_batch(holdings, index, or_, s, now)
    return IndexReport(
        items=len(changed),
        passages=passages,
        vectors=made,
        removed=removed,
        cost_usd=round(_embed_cost(ops, calls_before), 6),
        paused=paused,
    )


# --- the daily check (FR-13.6) and the working set --------------------------------------------


def _orphans(index: sqlite3.Connection, known: set[str]) -> int:
    """Rows of items not in indexed_item (or gone from base), and words rows of no passage."""
    n = 0
    with write_tx(index):
        pids = [
            r[0]
            for r in index.execute("SELECT id, item_id FROM passage").fetchall()
            if r[1] not in known
        ]
        _drop_passages(index, pids)
        n += len(pids)
        fids = [
            r[0]
            for r in index.execute("SELECT id, item_id FROM fact_entry").fetchall()
            if r[1] not in known
        ]
        _drop_facts(index, fids)
        n += len(fids)
        passage_ids = {r[0] for r in index.execute("SELECT id FROM passage")}
        fact_ids = {r[0] for r in index.execute("SELECT id FROM fact_entry")}
        for table, ids in (
            ("passage_words", passage_ids),
            ("passage_grams", passage_ids),
            ("fact_words", fact_ids),
        ):
            stray = [r[0] for r in index.execute(f"SELECT rowid FROM {table}") if r[0] not in ids]  # noqa: S608
            for rowid in stray:
                index.execute(f"DELETE FROM {table} WHERE rowid = ?", (rowid,))  # noqa: S608
            n += len(stray)
        if vectors.has_table(index):
            stray = [
                r[0]
                for r in index.execute("SELECT passage_id FROM passage_vec")
                if r[0] not in passage_ids
            ]
            n += vectors.drop(index, stray)
        n += entities.forget_strays(index, known)
    return n


def regroup_all(holdings: sqlite3.Connection, index: sqlite3.Connection) -> int:
    """Group every indexed item's people and places again from base (Phase 4 Task 5), at most
    INDEX_TX_PASSAGES items per transaction; then set the mark. Returns the items done. Run
    once after the upgrade that brings the entity tables, and by the daily check, which so
    also catches a sign of risk raised since an item was grouped."""
    ids = [r[0] for r in index.execute("SELECT item_id FROM indexed_item ORDER BY item_id")]
    for start in range(0, len(ids), INDEX_TX_PASSAGES):
        with write_tx(index):
            for item_id in ids[start : start + INDEX_TX_PASSAGES]:
                entities.refresh_entities(index, holdings, item_id)
    with write_tx(index):
        _set_mark(index, M_ENTITIES, "1")
    return len(ids)


def refresh_working_set(
    holdings: sqlite3.Connection, index: sqlite3.Connection, now: datetime
) -> int:
    """Recompute `live` for every indexed item; returns how many changed."""
    changed = 0
    rows = index.execute("SELECT item_id, captured_at, live FROM indexed_item").fetchall()
    for start in range(0, len(rows), INDEX_TX_PASSAGES):
        with write_tx(index):
            for item_id, captured_at, was in rows[start : start + INDEX_TX_PASSAGES]:
                live = _live(captured_at, current_facts(holdings, item_id), now)
                if int(live) == was:
                    continue
                changed += 1
                index.execute(
                    "UPDATE indexed_item SET live = ? WHERE item_id = ?", (int(live), item_id)
                )
                if vectors.has_table(index):
                    ids = [
                        r[0]
                        for r in index.execute(
                            "SELECT id FROM passage WHERE item_id = ? AND vector = 'done'",
                            (item_id,),
                        )
                    ]
                    vectors.set_live(index, ids, live)
    with write_tx(index):
        _set_mark(index, M_WORKING, now.astimezone(UTC).date().isoformat())
    return changed


def daily_due(index: sqlite3.Connection, now: datetime) -> bool:
    return _mark(index, M_DAILY) != now.astimezone(UTC).date().isoformat()


def daily_check(
    holdings: sqlite3.Connection,
    index: sqlite3.Connection,
    now: datetime,
    *,
    beat: Callable[[], None] | None = None,
) -> CheckReport:
    """FR-13.6: compare the index with base and fix every difference: rows of items gone or
    unknown, words rows of no passage, wrong versions, items missing. Then the working set is
    recomputed for every item, and the word tables are made again if deleted rows weigh on
    their ranks (`recreate_words`). Meaning entries follow in the next cycles."""
    bases = _scan(holdings)
    indexed = _indexed(index)
    gone = sorted(set(indexed) - set(bases))
    for item_id in gone:
        forget(index, item_id, purge=False)
    orphans = len(gone) + _orphans(index, set(indexed) - set(gone))
    fixed = missing = 0
    embed_from = _mark(index, M_EMBED_FROM)
    for b in bases.values():
        have = indexed.get(b.item_id)
        if have == b.version:
            continue
        _index_item(holdings, index, b, embed_from, now)
        if have is None:
            missing += 1
        else:
            fixed += 1
    refresh_working_set(holdings, index, now)
    regroup_all(holdings, index)
    # Deleted rows past a fifth of the live ones: the word tables are made again (0.4.2), which
    # also drops every deleted token. Otherwise 'optimize' merges them out (review I3).
    recreated = any(drift_past_share(d, live) for d, live in word_drift(index).values())
    if recreated:
        recreate_words(holdings, index, between=beat)
    else:
        purge_words(index)
    with write_tx(index):
        _set_mark(index, M_DAILY, now.astimezone(UTC).date().isoformat())
    return CheckReport(
        orphans_removed=orphans,
        versions_fixed=fixed,
        missing_added=missing,
        words_recreated=recreated,
    )


# --- the owner's commands ----------------------------------------------------------------------


def queue_held_vectors(index: sqlite3.Connection) -> int:
    """D3: every held passage becomes wanted, and later passages of older items are wanted too.
    Returns how many were queued. Sends nothing: the worker embeds them in its next cycles."""
    with write_tx(index):
        n = index.execute("UPDATE passage SET vector = 'wanted' WHERE vector = 'held'").rowcount
        _set_mark(index, M_RELEASED, _stamp(datetime.now(UTC)))
    return int(n)


def rebuild(index: sqlite3.Connection) -> None:
    """Drop every row (the owner's D3 answer is kept); the next cycles rebuild from base. The
    word tables are made again, empty, so their totals start from nothing (0.4.2)."""
    with write_tx(index):
        _drop_next(index)
        for table in _WORD_TABLES:
            _create_like(index, table, _next(table))
            index.execute(f"DROP TABLE {table}")
            index.execute(f"ALTER TABLE {_next(table)} RENAME TO {table}")
        index.execute("DELETE FROM passage")
        index.execute("DELETE FROM fact_entry")
        index.execute("DELETE FROM indexed_item")
        index.execute("DELETE FROM entity_item")
        index.execute("DELETE FROM entity")
        index.execute("DELETE FROM index_mark WHERE name != ?", (M_RELEASED,))
        if vectors.has_table(index):
            index.execute("DROP TABLE passage_vec")
            vectors.ensure_table(index)


def index_status(
    index: sqlite3.Connection, holdings: sqlite3.Connection, *, embed_model: str | None = None
) -> IndexStatus:
    """catching_up while a visible own or external item is missing from the index or indexed
    from another version (FR-13.5), or meaning entries are still being made; words_only while
    they are paused, with the reason, or were made by another model than `embed_model` (the
    one now set, when the caller knows it); meaning_held while some wait for the owner (D3)."""
    bases = _scan(holdings)
    indexed = _indexed(index)
    if any(indexed.get(b.item_id) != b.version for b in bases.values()):
        return IndexStatus("catching_up", CATCHING_UP_WORDS)
    if embed_model is not None and model_mismatch(index, embed_model):
        return IndexStatus("words_only", MODEL_CHANGED)
    counts = dict(
        index.execute(
            "SELECT vector, count(*) FROM passage WHERE vector IN ('wanted', 'held') "
            "GROUP BY vector"
        ).fetchall()
    )
    pause = _pause(index)
    if counts.get("wanted"):
        if pause is not None:
            return IndexStatus("words_only", pause["reason"])
        return IndexStatus("catching_up", CATCHING_UP_MEANING)
    if counts.get("held"):
        return IndexStatus("meaning_held", None)
    return IndexStatus("up_to_date", None)


# --- the worker's index pass -------------------------------------------------------------------


def index_pass(
    holdings: sqlite3.Connection,
    index: sqlite3.Connection,
    ops: sqlite3.Connection,
    audit: AuditLog,
    make_client: Callable[[InterpretSettings], OpenRouter],
    s: InterpretSettings,
    *,
    seconds: float,
    stop: Callable[[], bool],
    beat: Callable[[], None] | None = None,
    clock: Callable[[], float],
) -> tuple[IndexReport, CheckReport | None]:
    """`index_cycle` until nothing is left, `seconds` have passed or `stop()`; then, once the
    words have caught up, the daily check when it is due (so it never has a backlog to index).
    Returns the summed report, and the check's if one ran."""
    deadline = clock() + seconds
    total = IndexReport(0, 0, 0, 0, 0.0, None)
    settled = False
    or_ = make_client(s)
    try:
        while not stop():
            r = index_cycle(holdings, index, ops, audit, or_, s, datetime.now(UTC))
            total = IndexReport(
                items=total.items + r.items,
                passages=total.passages + r.passages,
                vectors=total.vectors + r.vectors,
                removed=total.removed + r.removed,
                cost_usd=round(total.cost_usd + r.cost_usd, 6),
                paused=r.paused,
            )
            if r.items == 0 and r.vectors == 0 and r.removed == 0:
                settled = True
                break
            if clock() >= deadline:
                break
            if beat is not None:
                beat()
    finally:
        or_.close()
    now = datetime.now(UTC)
    check = None
    if settled and not stop() and daily_due(index, now):
        check = daily_check(holdings, index, now, beat=beat)
    return total, check
