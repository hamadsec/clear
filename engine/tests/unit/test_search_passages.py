"""Cutting text into passages, and the engine's SQLite (Phase 4 Task 2).

Every text here is made up (FR-21.10).
"""

import sqlite3

import sqlite_vec

from clear.search.passages import PASSAGE_MAX, PASSAGES_PER_ITEM_MAX, cut
from clear.search.words import match_grams, match_words, tokens

FINNISH = (
    "Talossa on kolme huonetta ja pieni keittiö. Lasku maksetaan ensi kuussa! "
    "Onko auto korjattu? " * 40 + "\n\nToinen kappale alkaa tästä ja jatkuu vielä hetken. " * 30
)
URDU = "یہ ایک بنائی ہوئی بات ہے۔ کیا کل بارش ہوگی؟ ہم بازار گئے۔ " * 60
ONE_WORD = "a" * 5_000


def _check_cover(text: str) -> list[tuple[int, int]]:
    spans = cut(text)
    assert spans, "a text gives at least one passage"
    assert spans[0][0] == 0 and spans[-1][1] == len(text)
    for (_, e1), (s2, _) in zip(spans, spans[1:], strict=False):
        assert e1 == s2, "in order, no gap, no overlap"
    for s, e in spans:
        assert 0 < e - s <= PASSAGE_MAX
    return spans


def test_sqlite_vec_loads_in_the_engine_image() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        assert conn.execute("SELECT vec_version()").fetchone()[0].startswith("v0.1.9")
    finally:
        conn.close()


def test_sqlite_has_fts5_trigram_and_contentless_delete() -> None:
    assert sqlite3.sqlite_version_info >= (3, 43, 0)
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE g USING fts5(text, content='', contentless_delete=1, "
            "tokenize='trigram')"
        )
        conn.execute("INSERT INTO g (rowid, text) VALUES (7, 'talossa')")
        assert conn.execute("SELECT rowid FROM g WHERE g MATCH '\"talo\"'").fetchall() == [(7,)]
        conn.execute("DELETE FROM g WHERE rowid = 7")
        assert conn.execute("SELECT count(*) FROM g").fetchone()[0] == 0
    finally:
        conn.close()


def test_cut_covers_text_in_order_and_respects_max() -> None:
    fi = _check_cover(FINNISH)
    assert len(fi) > 1
    # A break at a paragraph when one is in reach, else after a sentence end.
    assert all(FINNISH[e - 1] in ".!?\n " for _, e in fi[:-1])
    ur = _check_cover(URDU)
    assert len(ur) > 1
    assert all(URDU[:e].rstrip()[-1] in "۔؟" for _, e in ur[:-1])
    word = _check_cover(ONE_WORD)
    assert [e - s for s, e in word] == [PASSAGE_MAX] * 4 + [5_000 - 4 * PASSAGE_MAX]
    assert cut("") == []
    assert _check_cover("short note") == [(0, 10)]


def test_cut_stops_at_the_passage_limit() -> None:
    spans = cut("b" * (PASSAGE_MAX * (PASSAGES_PER_ITEM_MAX + 3)))
    assert len(spans) == PASSAGES_PER_ITEM_MAX


def test_query_tokens_are_literals_never_syntax() -> None:
    assert tokens('Talo* OR "lasku" NEAR -x col:y ^z AND NOT') == [
        "talo",
        "or",
        "lasku",
        "near",
        "x",
        "col",
        "y",
        "z",
        "and",
        "not",
    ]
    assert tokens("*** --- \"\" ''") == []
    assert match_words([]) is None and match_grams(["ab"]) is None
    assert match_words(["or", "near"]) == '"or" "near"'
    assert match_grams(["ab", "talo"]) == '"talo"'
    assert tokens("کِتاب ZEBRA") == ["کِتاب", "zebra"]  # a diacritic stays inside its word
