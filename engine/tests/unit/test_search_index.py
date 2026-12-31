"""The search index: words, facts, versions, removal and the working set (Phase 4 Task 2).

Every text here is made up (FR-21.10). No test reaches the real OpenRouter.
"""

import re
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from clear.layers import Actor
from clear.search import indexer
from clear.search.passages import base_version
from clear.search.words import WordHit, search_index
from tests.unit.search_helpers import NOW, Idx, make_idx

BOTH = ("own", "external")
MARKER = "kirsikkapuu kukkii huomenna aamulla aikaisin"


@pytest.fixture
def idx(tmp_path: Path) -> Iterator[Idx]:
    i = make_idx(tmp_path)
    yield i
    for c in (i.index, i.holdings, i.env.ops, i.env.audit_conn):
        c.close()


def _items(hits: list[WordHit]) -> list[str]:
    return list(dict.fromkeys(h.item_id for h in hits))


def find(idx: Idx, query: str, *, live_only: bool = False) -> list[str]:
    return _items(search_index(idx.index, query, layers=BOTH, live_only=live_only, limit=50))


def test_fr_13_4_every_row_records_its_base_version(idx: Idx) -> None:
    a = idx.note("Made-up note about the blue umbrella.")
    b = idx.document()
    idx.reading(b, "Kuitti: sateenvarjo 12,50 euroa.")
    idx.fact(b, "amount", "12,50 euroa", amount="12.50", currency="EUR")
    idx.drain()
    for item_id in (a, b):
        item = idx.store.get(item_id)
        assert item is not None
        version = base_version(idx.holdings, item)
        for table in ("passage", "fact_entry", "indexed_item"):
            rows = idx.rows(f"SELECT base_version FROM {table} WHERE item_id = ?", item_id)  # noqa: S608
            assert all(r[0] == version for r in rows), table
        assert idx.rows("SELECT 1 FROM passage WHERE item_id = ?", item_id)
    assert idx.rows("SELECT 1 FROM fact_entry WHERE item_id = ?", b)


def test_index_holds_no_text(idx: Idx) -> None:
    note = idx.note(f"Made-up: {MARKER}. Muuta ei ole.")
    doc = idx.document()
    idx.reading(doc, f"Luettu teksti: {MARKER}!")
    idx.fact(note, "commitment", MARKER)
    idx.drain()
    assert find(idx, "kirsikkapuu") == [doc, note] or set(find(idx, "kirsikkapuu")) == {doc, note}
    idx.index.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    folder = idx.index_path.parent
    for f in folder.iterdir():
        data = f.read_bytes()
        assert MARKER.encode() not in data, f.name
        assert b"Muuta ei ole" not in data, f.name


QUERIES = [
    "umbrella",
    "sateenvarjo",
    "talo",
    "lasku",
    "kokous",
    "Tampere",
    "12,50",
    "blue umbrella",
    "made-up",
    "بارش",
]


def _snapshot(idx: Idx) -> list[list[tuple[object, ...]]]:
    out: list[list[tuple[object, ...]]] = []
    for q in QUERIES:
        hits = search_index(idx.index, q, layers=BOTH, live_only=False, limit=50)
        row: list[tuple[object, ...]] = []
        for h in hits:
            if h.passage_id is not None:
                p = idx.rows(
                    "SELECT item_id, source, reading_id, start, end FROM passage WHERE id = ?",
                    h.passage_id,
                )[0]
                row.append(("p", *tuple(p), round(h.rank, 9)))
            else:
                f = idx.rows(
                    "SELECT item_id, fact_id FROM fact_entry WHERE id = ?", h.fact_entry_id
                )[0]
                row.append(("f", *tuple(f), round(h.rank, 9)))
        out.append(row)
    return out


def _corpus(idx: Idx) -> None:
    idx.note("Made-up note: the blue umbrella is in the hall.")
    idx.note("Talossa on kolme huonetta. Laskun eräpäivä on perjantaina.")
    idx.note("Kokous Tampereella torstaina kello 10.")
    idx.note("یہ ایک بنائی ہوئی بات ہے۔ کیا کل بارش ہوگی؟")
    doc = idx.document()
    idx.reading(doc, "Kuitti: sateenvarjo 12,50 euroa, Tampere.")
    idx.fact(doc, "amount", "12,50 euroa", amount="12.50", currency="EUR")
    idx.fact(doc, "place", "Tampere")
    idx.note("Another made-up umbrella note, a red one.", layer="external")


def test_fr_13_2_destroy_and_rebuild_gives_same_results(idx: Idx) -> None:
    _corpus(idx)
    idx.drain()
    before = _snapshot(idx)
    assert sum(map(len, before)) >= 10, "not vacuous: the queries find things"
    indexer.rebuild(idx.index)
    assert idx.rows("SELECT count(*) FROM passage")[0][0] == 0
    assert all(not row for row in _snapshot(idx))
    idx.drain()
    assert _snapshot(idx) == before


def test_fr_13_5_changed_item_reindexed_within_two_cycles(idx: Idx) -> None:
    doc = idx.document()
    old = idx.reading(doc, "Vanha luenta: omenapuu ja päärynä.")
    idx.drain()
    assert find(idx, "omenapuu") == [doc]
    new = idx.reading(doc, "Uusi luenta: kirsikka ja luumu.", replace_current=True)
    idx.cycle()
    idx.cycle()
    assert find(idx, "kirsikka") == [doc]
    assert find(idx, "omenapuu") == []
    assert not idx.rows("SELECT 1 FROM passage WHERE reading_id = ?", old)
    assert idx.rows("SELECT 1 FROM passage WHERE reading_id = ?", new)
    assert indexer.index_status(idx.index, idx.holdings).state != "catching_up"


def test_fr_13_6_daily_check_repairs_divergence(idx: Idx) -> None:
    a = idx.note("Made-up note one about apples.")
    b = idx.note("Made-up note two about pears.")
    c = idx.note("Made-up note three about plums.")
    idx.drain()
    # An orphan passage of an item that does not exist, with words; an orphan words row;
    # a wrong version; an item missing from the index.
    idx.index.execute(
        "INSERT INTO passage (id, item_id, layer, source, start, end, base_version, vector) "
        "VALUES (90001, 'no-such-item', 'own', 'original', 0, 5, 'x', 'held')"
    )
    idx.index.execute("INSERT INTO passage_words (rowid, text) VALUES (90001, 'ghostword')")
    idx.index.execute("INSERT INTO passage_grams (rowid, text) VALUES (90002, 'ghostword')")
    idx.index.execute("UPDATE indexed_item SET base_version = 'wrong' WHERE item_id = ?", (b,))
    idx.index.execute("UPDATE passage SET base_version = 'wrong' WHERE item_id = ?", (b,))
    indexer.forget(idx.index, c)
    assert indexer.index_status(idx.index, idx.holdings).state == "catching_up"
    report = indexer.daily_check(idx.holdings, idx.index, NOW)
    assert report.orphans_removed >= 2
    assert report.versions_fixed == 1
    assert report.missing_added == 1
    assert find(idx, "ghostword") == []
    assert not idx.rows("SELECT 1 FROM passage WHERE item_id = 'no-such-item'")
    assert find(idx, "plums") == [c] and find(idx, "pears") == [b] and find(idx, "apples") == [a]
    assert indexer.index_status(idx.index, idx.holdings).state != "catching_up"
    again = indexer.daily_check(idx.holdings, idx.index, NOW)
    assert (again.orphans_removed, again.versions_fixed, again.missing_added) == (0, 0, 0)


def _rows_of(idx: Idx, item_id: str, passage_ids: list[int], fact_ids: list[int]) -> int:
    n = 0
    for table in ("passage", "fact_entry", "indexed_item"):
        n += len(idx.rows(f"SELECT 1 FROM {table} WHERE item_id = ?", item_id))  # noqa: S608
    for table in ("passage_words", "passage_grams"):
        for pid in passage_ids:
            n += len(idx.rows(f"SELECT 1 FROM {table} WHERE rowid = ?", pid))  # noqa: S608
    for pid in passage_ids:
        n += len(idx.rows("SELECT 1 FROM passage_vec WHERE passage_id = ?", pid))
    for fid in fact_ids:
        n += len(idx.rows("SELECT 1 FROM fact_words WHERE rowid = ?", fid))
    return n


def test_review_focus_1_retracted_item_forgotten(idx: Idx) -> None:
    gone = idx.note("Made-up note about a violet kite.")
    idx.fact(gone, "person", "Aino Virtanen")
    kept = idx.note("Made-up note about a green kite.")
    idx.drain(embed=True, s=idx.settings(embed_from="2000-01-01T00:00:00.000000Z"))
    pids = [r[0] for r in idx.rows("SELECT id FROM passage WHERE item_id = ?", gone)]
    fids = [r[0] for r in idx.rows("SELECT id FROM fact_entry WHERE item_id = ?", gone)]
    assert pids and fids and _rows_of(idx, gone, pids, fids) > 0
    assert idx.rows("SELECT 1 FROM passage_vec WHERE passage_id = ?", pids[0])
    assert idx.store.retract(gone, Actor("owner", "owner"))
    assert indexer.forget(idx.index, gone) > 0
    assert _rows_of(idx, gone, pids, fids) == 0
    assert find(idx, "violet") == [] and find(idx, "virtanen") == []
    assert find(idx, "kite") == [kept]
    assert indexer.forget(idx.index, gone) == 0


def _index_bytes(idx: Idx) -> bytes:
    idx.index.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    folder = idx.index_path.parent
    return b"".join(f.read_bytes() for f in sorted(folder.iterdir()) if f.is_file())


def test_retracted_words_leave_the_index_file(idx: Idx) -> None:
    """Phase 4 review I3: a forgotten item's tokens (words, fragments, facts) are merged out
    of the contentless-delete tables, and secure_delete zeroes the freed pages."""
    gone = idx.note("Made-up note: qqzorblat loistaa.")
    idx.fact(gone, "person", "Qqxenia Virtanen")
    idx.note("Made-up note about a green kite.")
    idx.drain()
    before = _index_bytes(idx)
    assert b"qqzorblat" in before and b"qqxenia" in before, "not vacuous"
    assert b"zor" in before  # a trigram of the word, in passage_grams
    assert idx.store.retract(gone, Actor("owner", "owner"))
    idx.cycle()
    after = _index_bytes(idx)
    assert b"qqzorblat" not in after and b"qqxenia" not in after
    assert b"zor" not in after


def test_forget_on_its_own_purges_and_the_daily_check_merges(idx: Idx) -> None:
    gone = idx.note("Made-up note: qqmurkel lentää.")
    idx.note("Made-up note about a green kite.")
    idx.drain()
    assert b"qqmurkel" in _index_bytes(idx)
    assert idx.store.retract(gone, Actor("owner", "owner"))
    assert indexer.forget(idx.index, gone) > 0  # as the askline's /forget runs it
    assert b"qqmurkel" not in _index_bytes(idx)
    stale = idx.note("Made-up note: qqplinth.")
    idx.drain()
    idx.index.execute(
        "DELETE FROM passage_words WHERE rowid IN (SELECT id FROM passage WHERE item_id = ?)",
        (stale,),
    )
    assert b"qqplinth" in _index_bytes(idx)  # a tombstone only
    indexer.daily_check(idx.holdings, idx.index, NOW + timedelta(days=1))
    assert b"qqplinth" not in _index_bytes(idx)


def test_index_store_has_secure_delete(idx: Idx) -> None:
    assert idx.index.execute("PRAGMA secure_delete").fetchone()[0] == 1


def test_locked_never_indexed_by_the_worker(idx: Idx) -> None:
    planted = idx.note("Made-up locked words: salasana kaktus.", layer="locked")
    idx.note("Made-up ordinary note: kaktus.")
    idx.drain()
    assert not idx.rows("SELECT 1 FROM passage WHERE item_id = ?", planted)
    assert not idx.rows("SELECT 1 FROM indexed_item WHERE item_id = ?", planted)
    assert find(idx, "salasana") == []
    assert indexer.index_status(idx.index, idx.holdings).state != "catching_up"
    assert indexer.daily_check(idx.holdings, idx.index, NOW).missing_added == 0


def test_search_code_in_the_worker_never_names_the_locked_store() -> None:
    folder = Path(indexer.__file__).parent
    forbidden = re.compile(
        r"Store\.LOCKED|locked\.db|artifacts-locked|data/locked|Store\(\s*['\"]locked"
    )
    checked = []
    for name in ("indexer", "vectors", "passages", "estimate", "ask", "server"):
        p = folder / f"{name}.py"
        if p.exists():
            assert not forbidden.search(p.read_text(encoding="utf-8")), p.name
            checked.append(name)
    assert {"indexer", "vectors", "passages", "estimate"} <= set(checked)


def test_trigram_finds_finnish_inflected_and_partial_words(idx: Idx) -> None:
    house = idx.note("Made-up: talossa asuu kissa.")
    bill = idx.note("Made-up: laskun eräpäivä on huomenna.")
    idx.drain()
    assert find(idx, "talo") == [house]
    assert find(idx, "lasku") == [bill]
    assert find(idx, "talossa") == [house]


def test_urdu_exact_word_found(idx: Idx) -> None:
    urdu = idx.note("یہ ایک بنائی ہوئی بات ہے۔ کیا کل بارش ہوگی؟")
    idx.note("Made-up English note with no Urdu.")
    idx.drain()
    assert find(idx, "بارش") == [urdu]
    assert find(idx, "بازار") == []


def test_fts_operators_are_searched_as_text(idx: Idx) -> None:
    near = idx.note("Made-up: the shop is near the station, or so they say.")
    idx.drain()
    for q in [
        '"',
        "*",
        "NEAR",
        "OR",
        "-x",
        "col:x",
        'a"b',
        "NEAR(a b)",
        "^start",
        "x" * 10_000,
        "AND NOT",
        "(",
        "text:near",
        "😀",
        "",
        "   ",
        "a",
        "ab",
    ]:
        search_index(idx.index, q, layers=BOTH, live_only=False, limit=10)
    assert find(idx, "NEAR") == [near]
    assert find(idx, "OR") == [near]
    assert find(idx, "near*") == [near]


def test_working_set_rule(idx: Idx) -> None:
    old = idx.note("Made-up old note: lumiukko.", captured=NOW - timedelta(days=400))
    dated = idx.note("Made-up old note with a date: lumiukko.", captured=NOW - timedelta(days=400))
    idx.fact(dated, "date", "next month", iso_date=(NOW + timedelta(days=30)).date().isoformat())
    stale = idx.note("Made-up old note, old date: lumiukko.", captured=NOW - timedelta(days=400))
    idx.fact(stale, "date", "long ago", iso_date=(NOW - timedelta(days=60)).date().isoformat())
    recent = idx.note("Made-up recent note: lumiukko.", captured=NOW - timedelta(days=10))
    idx.drain()
    live = {r[0]: r[1] for r in idx.rows("SELECT item_id, live FROM indexed_item")}
    assert live == {old: 0, dated: 1, stale: 0, recent: 1}
    assert set(find(idx, "lumiukko", live_only=True)) == {dated, recent}
    assert set(find(idx, "lumiukko")) == {old, dated, stale, recent}
    # A day later in time, recomputed once a day: the recent note is still in, and after a
    # year it is out.
    indexer.daily_check(idx.holdings, idx.index, NOW + timedelta(days=400))
    live = {r[0]: r[1] for r in idx.rows("SELECT item_id, live FROM indexed_item")}
    assert live[recent] == 0 and live[dated] == 0


def test_fact_words_are_searched(idx: Idx) -> None:
    doc = idx.document()
    idx.fact(doc, "amount", "kaksitoista euroa", amount="12.50", currency="EUR")
    idx.fact(doc, "date", "ensi perjantai", iso_date="2027-03-05")
    idx.drain()
    assert find(idx, "kaksitoista") == [doc]
    assert find(idx, "EUR") == [doc]
    assert find(idx, "2027-03-05") == [doc]
    hits = search_index(idx.index, "EUR", layers=BOTH, live_only=False, limit=10)
    assert hits and hits[0].fact_entry_id is not None and hits[0].passage_id is None


def test_layers_are_filtered(idx: Idx) -> None:
    own = idx.note("Made-up own note: majakka.")
    ext = idx.note("Made-up external note: majakka.", layer="external")
    idx.drain()
    assert _items(
        search_index(idx.index, "majakka", layers=("own",), live_only=False, limit=9)
    ) == [own]
    assert _items(
        search_index(idx.index, "majakka", layers=("external",), live_only=False, limit=9)
    ) == [ext]
    assert search_index(idx.index, "majakka", layers=(), live_only=False, limit=9) == []
    assert search_index(idx.index, "majakka", layers=("locked",), live_only=False, limit=9) == []


def test_status_names_catching_up_and_held(idx: Idx) -> None:
    assert indexer.index_status(idx.index, idx.holdings).state == "up_to_date"
    idx.note("Made-up note: aurinko.")
    assert indexer.index_status(idx.index, idx.holdings).state == "catching_up"
    idx.drain()
    assert indexer.index_status(idx.index, idx.holdings).state == "meaning_held"


def test_word_ties_follow_item_and_offset_not_row_id(idx: Idx) -> None:
    """Equal ranks are ordered by item id and the passage's place in it, never by its row id,
    which a re-index or a rebuild gives out again in another order (Task 6, FR-13.2)."""
    text = "Made-up twin note: the copper kettle is kept in the attic."
    first, second, third = (idx.note(text) for _ in range(3))
    idx.drain()
    idx.fact(first, "commitment", "made-up zq value")  # first is indexed again: a newer row id
    idx.drain()
    pids = {
        r[0]: r[1] for r in idx.rows("SELECT item_id, id FROM passage WHERE source = 'original'")
    }
    assert pids[first] > pids[third], "not vacuous: the row ids are out of item order"
    hits = search_index(idx.index, "copper kettle", layers=BOTH, live_only=False, limit=10)
    assert [h.item_id for h in hits if h.passage_id is not None] == [first, second, third]
