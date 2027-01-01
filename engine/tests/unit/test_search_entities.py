"""People and places found by Clear (Phase 4 Task 5): FR-4.1, FR-4.4, FR-13.2.

Every name and text here is made up (FR-21.10). No test reaches the real OpenRouter.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from clear.db import write_tx
from clear.layers import Actor
from clear.search import entities, indexer
from clear.search.entities import EntityOut, entity_history, entity_key, list_entities
from tests.unit.search_helpers import Idx, make_idx

OWNER = Actor("owner", "owner")


@pytest.fixture
def idx(tmp_path: Path) -> Iterator[Idx]:
    i = make_idx(tmp_path)
    yield i
    for c in (i.index, i.holdings, i.env.ops, i.env.audit_conn):
        c.close()


def found(idx: Idx, *, kind: str | None = None, q: str | None = None) -> list[EntityOut]:
    return list_entities(idx.index, idx.holdings, kind=kind, q=q, limit=100)


def named(idx: Idx, name: str, kind: str = "person") -> EntityOut:
    (e,) = [e for e in found(idx, kind=kind) if e.name == name]
    return e


def names(idx: Idx, **kw: str) -> dict[str, int]:
    return {e.name: e.items for e in found(idx, **kw)}


def on(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(tzinfo=UTC)


def test_fr_4_1_item_associated_with_the_people_and_places_it_mentions(idx: Idx) -> None:
    a = idx.note("Made-up: met Aino Lehto at the market in Kotka.")
    idx.fact(a, "person", "Aino Lehto")
    idx.fact(a, "place", "Kotka")
    idx.fact(a, "amount", "12 euroa", amount="12", currency="EUR")
    b = idx.note("Made-up: Aino Lehto called about the boat.")
    idx.fact(b, "person", "Aino Lehto")
    idx.drain()
    assert names(idx, kind="person") == {"Aino Lehto": 2}
    assert names(idx, kind="place") == {"Kotka": 1}
    assert {e.kind for e in found(idx)} == {"person", "place"}
    aino = named(idx, "Aino Lehto")
    assert {r.item.id for r in entity_history(idx.index, idx.holdings, aino.id)} == {a, b}
    kotka = named(idx, "Kotka", "place")
    assert [r.item.id for r in entity_history(idx.index, idx.holdings, kotka.id)] == [a]
    # The item page's links: each person or place fact names its group.
    links = entities.entities_of_item(idx.index, idx.holdings, a)
    assert sorted(links.values()) == sorted([aino.id, kotka.id]) and len(links) == 2


def test_fr_4_4_history_is_ordered_by_when_it_happened(idx: Idx) -> None:
    late = idx.note("Made-up: lunch with Veikko Saari.", captured=on("2026-05-03T09:00:00"))
    early = idx.note("Made-up: Veikko Saari moved in.", captured=on("2025-01-10T18:30:00"))
    mid = idx.note("Made-up: Veikko Saari's birthday.", captured=on("2026-01-20T12:00:00"))
    for item in (late, early, mid):
        idx.fact(item, "person", "Veikko Saari")
    idx.fact(mid, "person", "veikko saari")  # twice in one item: one row for the item
    idx.drain()
    v = named(idx, "Veikko Saari")
    assert v.items == 3
    rows = entity_history(idx.index, idx.holdings, v.id)
    assert [r.item.id for r in rows] == [early, mid, late]
    assert [r.happened_at for r in rows] == [r.item.captured_at for r in rows]
    assert rows[0].happened_at.startswith("2025-01-10T18:30:00")


def test_grouping_is_exact_after_folding(idx: Idx) -> None:
    a = idx.note("Made-up one.")
    b = idx.note("Made-up two.")
    c = idx.note("Made-up three.")
    idx.fact(a, "person", "Anna")
    idx.fact(b, "person", "ANNA")
    idx.fact(c, "person", "  Anna,  ")
    idx.fact(c, "person", "Anna K.")
    # Urdu: the same name in Arabic presentation forms is one person after NFKC.
    idx.fact(a, "person", "علی")
    idx.fact(b, "person", "ﻋﻠﯽ")
    # The same word as a person and as a place is two groups.
    idx.fact(a, "person", "Turku")
    idx.fact(b, "place", "Turku")
    idx.drain()
    people = names(idx, kind="person")
    # The most frequent spelling names the group ("Anna" twice, "ANNA" once).
    assert people == {"Anna": 3, "Anna K.": 1, "علی": 2, "Turku": 1}
    assert names(idx, kind="place") == {"Turku": 1}
    assert entity_key("  Anna,  ") == entity_key("ANNA") == "anna"
    assert entity_key("Anna K.") == "anna k"
    assert entity_key("ﻋﻠﯽ") == entity_key("علی")
    assert entity_key("«Kotka»") == "kotka" and entity_key(" ... ") == ""


def test_a_tie_in_spelling_goes_to_the_first_seen(idx: Idx) -> None:
    first = idx.note("Made-up first.", captured=on("2025-03-01T08:00:00"))
    second = idx.note("Made-up second.", captured=on("2026-03-01T08:00:00"))
    idx.fact(second, "place", "HAMINA")
    idx.fact(first, "place", "Hamina")
    idx.drain()
    assert names(idx, kind="place") == {"Hamina": 2}


def test_retracted_item_leaves_its_entities(idx: Idx) -> None:
    gone = idx.note("Made-up: Pekka Oja and Liisa Mäki.")
    idx.fact(gone, "person", "Pekka Oja")
    idx.fact(gone, "person", "Liisa Mäki")
    kept = idx.note("Made-up: Liisa Mäki again.")
    idx.fact(kept, "person", "Liisa Mäki")
    idx.drain()
    pekka = named(idx, "Pekka Oja")
    assert idx.store.retract(gone, OWNER)
    # Before the worker notices, the read already checks base: nothing of it is shown.
    assert names(idx) == {"Liisa Mäki": 1}
    assert entity_history(idx.index, idx.holdings, pekka.id) == []
    assert entities.get_entity(idx.index, idx.holdings, pekka.id) is None
    idx.drain()
    assert not idx.rows("SELECT 1 FROM entity_item WHERE item_id = ?", gone)
    assert not idx.rows("SELECT 1 FROM entity WHERE id = ?", pekka.id)
    assert names(idx) == {"Liisa Mäki": 1}


def test_a_name_kept_through_a_reinterpretation_keeps_its_id(idx: Idx) -> None:
    item = idx.note("Made-up: Oona Kivi at the lake.")
    idx.fact(item, "person", "Oona Kivi")
    idx.drain()
    before = named(idx, "Oona Kivi").id
    idx.fact(item, "place", "Saimaa")  # a new applied proposal: a new base version
    idx.drain()
    assert named(idx, "Oona Kivi").id == before
    assert names(idx, kind="place") == {"Saimaa": 1}


def test_a_fact_no_longer_current_is_not_shown(idx: Idx) -> None:
    item = idx.note("Made-up: Eero Laine.")
    fid = idx.fact(item, "person", "Eero Laine")
    idx.drain()
    with write_tx(idx.holdings):
        idx.holdings.execute(
            "UPDATE proposal SET status = 'reverted' WHERE id = "
            "(SELECT proposal_id FROM fact WHERE id = ?)",
            (fid,),
        )
    assert names(idx) == {}
    assert entities.entities_of_item(idx.index, idx.holdings, item) == {}


def test_fr_13_2_entities_rebuilt_from_base(idx: Idx) -> None:
    a = idx.note("Made-up: Sanna Aho in Lahti.")
    idx.fact(a, "person", "Sanna Aho")
    idx.fact(a, "place", "Lahti")
    b = idx.note("Made-up: Sanna Aho in Pori.")
    idx.fact(b, "person", "Sanna Aho")
    idx.fact(b, "place", "Pori")
    idx.drain()
    shown = sorted((e.kind, e.name, e.items) for e in found(idx))
    indexer.rebuild(idx.index)
    assert found(idx) == [] and not idx.rows("SELECT 1 FROM entity")
    idx.drain()
    assert sorted((e.kind, e.name, e.items) for e in found(idx)) == shown
    # An index made before the entity tables (the upgrade): the next cycle groups every item
    # from base, without indexing its words again.
    with write_tx(idx.index):
        idx.index.execute("DELETE FROM entity_item")
        idx.index.execute("DELETE FROM entity")
        idx.index.execute("DELETE FROM index_mark WHERE name = ?", (indexer.M_ENTITIES,))
    r = idx.cycle()
    assert r.items == 0
    assert sorted((e.kind, e.name, e.items) for e in found(idx)) == shown


def test_daily_check_removes_stray_groups(idx: Idx) -> None:
    item = idx.note("Made-up: Aku Rinne.")
    idx.fact(item, "person", "Aku Rinne")
    idx.drain()
    with write_tx(idx.index):
        idx.index.execute(
            "INSERT INTO entity (kind, key) VALUES ('place', 'made-up-key-of-no-item')"
        )
        eid = idx.index.execute("SELECT id FROM entity WHERE key = 'made-up-key-of-no-item'")
        stray = eid.fetchone()[0]
        idx.index.execute(
            "INSERT INTO entity_item (entity_id, item_id, fact_id, happened_at) "
            "VALUES (?, 'no-such-item', 'no-such-fact', '2026-01-01T00:00:00.000000Z')",
            (stray,),
        )
    indexer.daily_check(idx.holdings, idx.index, datetime.now(UTC))
    assert not idx.rows("SELECT 1 FROM entity WHERE id = ?", stray)
    assert names(idx) == {"Aku Rinne": 1}


def test_risk_flagged_items_not_grouped(idx: Idx) -> None:
    risky = idx.note("Made-up: a worrying note naming Ilmari Koski.", risk=True)
    idx.fact(risky, "person", "Ilmari Koski")
    fine = idx.note("Made-up: Ilmari Koski fixed the fence.")
    idx.fact(fine, "person", "Ilmari Koski")
    idx.drain()
    assert names(idx) == {"Ilmari Koski": 1}
    assert not idx.rows("SELECT 1 FROM entity_item WHERE item_id = ?", risky)
    # A sign of risk raised after grouping: hidden at once, and the daily check regroups.
    with write_tx(idx.holdings):
        idx.holdings.execute(
            "INSERT INTO item_flag (item_id, kind, source, at) VALUES (?, 'risk', 'derive', ?)",
            (fine, "2027-01-01T00:00:00.000000Z"),
        )
    assert names(idx) == {}
    indexer.daily_check(idx.holdings, idx.index, datetime.now(UTC))
    assert not idx.rows("SELECT 1 FROM entity")


def test_locked_items_are_never_grouped(idx: Idx) -> None:
    locked = idx.note("Made-up locked: Heikki Salo.", layer="locked")
    idx.drain()
    assert not idx.rows("SELECT 1 FROM entity_item WHERE item_id = ?", locked)
    assert names(idx) == {}


def test_names_are_filtered_by_folded_words_and_limited(idx: Idx) -> None:
    item = idx.note("Made-up list of names.")
    for n in ("Maija Puu", "Matti Puu", "Sirpa Kallio"):
        idx.fact(item, "person", n)
    idx.fact(item, "place", "Puumala")
    idx.drain()
    assert set(names(idx, q="PUU")) == {"Maija Puu", "Matti Puu", "Puumala"}
    assert set(names(idx, q="puu", kind="person")) == {"Maija Puu", "Matti Puu"}
    assert names(idx, q='" OR 1=1 --') == {}
    assert len(list_entities(idx.index, idx.holdings, kind=None, q=None, limit=2)) == 2
    assert list_entities(idx.index, idx.holdings, kind="thing", q=None, limit=10) == []


def test_the_index_holds_no_name(idx: Idx) -> None:
    item = idx.note("Made-up: nothing else here.")
    idx.fact(item, "person", "Zyxwan Qorbel-Umlaut")
    idx.drain()
    assert names(idx) == {"Zyxwan Qorbel-Umlaut": 1}
    idx.index.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for f in idx.index_path.parent.iterdir():
        if f.is_file():
            assert b"Zyxwan Qorbel-Umlaut" not in f.read_bytes(), f.name
            assert b"zyxwan qorbel-umlaut" not in f.read_bytes(), f.name


def test_entities_need_the_tables_the_worker_makes(idx: Idx) -> None:
    with write_tx(idx.index):
        idx.index.execute("DROP TABLE entity_item")
    assert found(idx) == []
    assert entities.get_entity(idx.index, idx.holdings, 1) is None
    assert entities.entities_of_item(idx.index, idx.holdings, "x") == {}
