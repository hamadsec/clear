"""Word search: what the owner types, turned into FTS5 string literals by code, never syntax.

`search_index` reads index.db (the api opens it read-only); `search_locked` and the locked words
writers work on whatever connection they are handed, which is only ever locked.db, by the api.
Nothing here keeps or logs a query: it is content.
"""

import sqlite3
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass

from clear.db import write_tx

QUERY_MAX_CHARS = 200
QUERY_MAX_TOKENS = 12
GRAM_MIN_CHARS = 3  # the trigram index needs three characters to match anything
RRF_K = 60  # reciprocal rank fusion: score = sum of 1 / (RRF_K + rank) over the lists
INDEXED_LAYERS = ("own", "external")


# The word tables (all FTS5, content='', contentless_delete=1) whose totals `fts_drift` reads.
WORD_TABLES = frozenset({"passage_words", "passage_grams", "fact_words", "locked_words"})
# A word table is made again from base once its deleted rows pass this share of its live rows.
WORDS_REDO_SHARE = 0.2


def _varint(data: bytes, at: int) -> tuple[int, int]:
    """One SQLite varint (big-endian, 7 bits a byte, the ninth byte whole) and where it ends."""
    value = 0
    for n in range(9):
        if at >= len(data):
            raise ValueError("a varint runs past its record")
        byte = data[at]
        at += 1
        if n == 8:
            return (value << 8) | byte, at
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            return value, at
    raise AssertionError("unreachable")


def fts_drift(conn: sqlite3.Connection, table: str) -> tuple[int, int]:
    """(deleted, live) rows of a contentless-delete word table, read from its shadow tables.

    bm25 takes the row total from the averages record (%_data id 1, sqlite.org/fts5.html 9.2.3:
    "The first varint contains the total number of rows in the FTS5 table"). A DELETE on a
    contentless-delete table removes the row's %_docsize entry but never lowers that total, and
    neither 'optimize' nor 'merge' does (checked on SQLite 3.46.1). So the deleted rows bm25
    still counts are the total less the %_docsize rows. Read it outside a write transaction:
    the record is written at commit. A table never written has no record: (0, live)."""
    if table not in WORD_TABLES:
        raise ValueError("not a word table")
    live = int(conn.execute(f"SELECT count(*) FROM {table}_docsize").fetchone()[0])  # noqa: S608
    row = conn.execute(f"SELECT block FROM {table}_data WHERE id = 1").fetchone()  # noqa: S608
    if row is None or not row[0]:
        return 0, live
    total, _ = _varint(bytes(row[0]), 0)
    return max(0, total - live), live


def drift_past_share(deleted: int, live: int) -> bool:
    """True once deleted rows pass WORDS_REDO_SHARE of the live ones."""
    return deleted > live * WORDS_REDO_SHARE


def fold(text: str) -> str:
    """The one normal form for indexed text and for queries alike."""
    return unicodedata.normalize("NFKC", text).casefold()


def _token_char(ch: str) -> bool:
    # Letters, digits and marks: a diacritic stays inside its word, as the unicode61 tokenizer
    # (remove_diacritics 0) keeps it.
    return unicodedata.category(ch)[0] in "LNM"


def tokens(query: str) -> list[str]:
    """NFKC, casefold, split on anything that is not a letter, digit or mark; empties dropped."""
    out: list[str] = []
    word: list[str] = []
    for ch in fold(query):
        if _token_char(ch):
            word.append(ch)
        elif word:
            out.append("".join(word))
            word = []
    if word:
        out.append("".join(word))
    return out


def _literal(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def match_words(toks: list[str], *, any_word: bool = False) -> str | None:
    """'"tok1" "tok2"': each token a quoted literal, so FTS5 reads no operator in it. With
    `any_word`, '"tok1" OR "tok2"': the OR is written by code, between literals, never typed."""
    if not toks:
        return None
    return (" OR " if any_word else " ").join(_literal(t) for t in toks)


def match_grams(toks: list[str], *, any_word: bool = False) -> str | None:
    """As match_words, over tokens of 3 or more characters only; None if there are none."""
    return match_words([t for t in toks if len(t) >= GRAM_MIN_CHARS], any_word=any_word)


def query_tokens(query: str) -> list[str]:
    return tokens(query[:QUERY_MAX_CHARS])[:QUERY_MAX_TOKENS]


@dataclass(frozen=True)
class WordHit:
    passage_id: int | None
    fact_entry_id: int | None
    item_id: str
    rank: float  # fused score: higher is better


def _layers(layers: Collection[str]) -> list[str]:
    return sorted(set(layers) & set(INDEXED_LAYERS))


def _ranked(
    index: sqlite3.Connection,
    table: str,
    join: str,
    match: str,
    layers: list[str],
    live_only: bool,
    limit: int,
) -> list[tuple[int, str, tuple[str, int]]]:
    """(row id, item id, place): best first. Equal ranks go by the item and the row's place in
    it, never by the row id, which a re-index or a rebuild gives out again (Task 6, FR-13.2)."""
    marks = ",".join("?" for _ in layers)
    live = " AND ii.live = 1" if live_only else ""
    where, at = _PLACE[join]
    sql = (
        f"SELECT e.id, e.item_id, {where}, {at} FROM {table} JOIN {join} e "  # noqa: S608
        f"ON e.id = {table}.rowid JOIN indexed_item ii ON ii.item_id = e.item_id "
        f"WHERE {table} MATCH ? AND e.layer IN ({marks}) AND e.layer != 'locked'{live} "
        f"ORDER BY {table}.rank, e.item_id, {where}, {at} LIMIT ?"
    )
    return [(r[0], r[1], (r[2], r[3])) for r in index.execute(sql, (match, *layers, limit))]


# A row's place in its item, stable across a rebuild: a passage by its source, reading and
# offset, a fact by its id.
_PLACE = {
    "passage": ("e.source || ':' || coalesce(e.reading_id, '')", "e.start"),
    "fact_entry": ("e.fact_id", "length(e.fact_id)"),  # one fact per fact id: `at` is filler
}


def search_index(
    index: sqlite3.Connection,
    query: str,
    *,
    layers: Collection[str],
    live_only: bool,
    limit: int,
    any_word: bool = False,
) -> list[WordHit]:
    """Passages and facts matching every word, by whole words and by three-letter fragments
    (partial Finnish words), fused by rank. Hits are index rows: the caller re-checks each
    against base before showing anything. `any_word`: passages matching any of the words,
    best first (a question's words, for Ask, Phase 4 Task 3)."""
    toks = query_tokens(query)
    allowed = _layers(layers)
    words = match_words(toks, any_word=any_word)
    if words is None or not allowed or limit <= 0:
        return []
    grams = match_grams(toks, any_word=any_word)
    lists: list[list[tuple[str, int, str, tuple[str, int]]]] = [
        [
            ("p", i, item, place)
            for i, item, place in _ranked(
                index, "passage_words", "passage", words, allowed, live_only, limit
            )
        ],
        [
            ("f", i, item, place)
            for i, item, place in _ranked(
                index, "fact_words", "fact_entry", words, allowed, live_only, limit
            )
        ],
    ]
    if grams is not None:
        lists.append(
            [
                ("p", i, item, place)
                for i, item, place in _ranked(
                    index, "passage_grams", "passage", grams, allowed, live_only, limit
                )
            ]
        )
    scores: dict[tuple[str, int], float] = {}
    items: dict[tuple[str, int], str] = {}
    places: dict[tuple[str, int], tuple[str, int]] = {}
    for ranked in lists:
        for rank, (kind, row_id, item_id, place) in enumerate(ranked, start=1):
            key = (kind, row_id)
            scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank)
            items[key] = item_id
            places[key] = place
    # Ties by item and place, not row id (Task 6): the same order after a rebuild.
    order = sorted(scores, key=lambda k: (-scores[k], k[0], items[k], places[k]))[:limit]
    return [
        WordHit(
            passage_id=row_id if kind == "p" else None,
            fact_entry_id=row_id if kind == "f" else None,
            item_id=items[(kind, row_id)],
            rank=scores[(kind, row_id)],
        )
        for kind, row_id in order
    ]


# --- locked words: in locked.db only, written by the api --------------------------------------


def search_locked(locked: sqlite3.Connection, query: str, *, limit: int) -> list[str]:
    """Ids of locked items whose text holds every word. Words only: no fragments, no meaning."""
    words = match_words(query_tokens(query))
    if words is None or limit <= 0:
        return []
    rows = locked.execute(
        "SELECT li.item_id FROM locked_words JOIN locked_words_item li "
        "ON li.rowid = locked_words.rowid WHERE locked_words MATCH ? "
        "ORDER BY locked_words.rank, li.item_id LIMIT ?",
        (words, limit),
    )
    return [r[0] for r in rows]


def index_locked_text(locked: sqlite3.Connection, item_id: str, text: str) -> None:
    """Add a locked text item's words. The caller holds write_tx (the capture's)."""
    cur = locked.execute("INSERT INTO locked_words_item (item_id) VALUES (?)", (item_id,))
    locked.execute(
        "INSERT INTO locked_words (rowid, text) VALUES (?, ?)", (cur.lastrowid, fold(text))
    )


def forget_locked_text(locked: sqlite3.Connection, item_id: str) -> None:
    """Remove an item's words, if it has any. The caller holds write_tx (the retract's).

    The DELETE alone leaves the tokens in the file under a tombstone until a merge
    (sqlite.org/fts5.html, 'deletemerge'); 'optimize' merges the small table at once and
    secure_delete, on for locked.db, zeroes the freed pages (Phase 4 review I3)."""
    row = locked.execute(
        "SELECT rowid FROM locked_words_item WHERE item_id = ?", (item_id,)
    ).fetchone()
    if row is None:
        return
    locked.execute("DELETE FROM locked_words WHERE rowid = ?", (row[0],))
    locked.execute("DELETE FROM locked_words_item WHERE rowid = ?", (row[0],))
    locked.execute("INSERT INTO locked_words (locked_words) VALUES ('optimize')")


def locked_text_items(locked: sqlite3.Connection) -> int:
    return int(
        locked.execute(
            "SELECT count(*) FROM item i JOIN original o ON o.item_id = i.id "
            "WHERE o.text IS NOT NULL"
        ).fetchone()[0]
    )


def locked_words_rows(locked: sqlite3.Connection) -> int:
    return int(locked.execute("SELECT count(*) FROM locked_words_item").fetchone()[0])


def rebuild_locked_words(locked: sqlite3.Connection) -> int:
    """Index every locked text item afresh; return how many. In its own write_tx (api start,
    when `locked_words_rows` differs from `locked_text_items`)."""
    with write_tx(locked):
        locked.execute("INSERT INTO locked_words (locked_words) VALUES ('delete-all')")
        locked.execute("DELETE FROM locked_words_item")
        rows = locked.execute(
            "SELECT i.id, o.text FROM item i JOIN original o ON o.item_id = i.id "
            "WHERE o.text IS NOT NULL ORDER BY i.id"
        ).fetchall()
        for item_id, text in rows:
            index_locked_text(locked, item_id, text)
    return len(rows)
