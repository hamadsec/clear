"""People and places found by Clear (Phase 4 Task 5, FR-4.1 and FR-4.4).

The worker groups the facts of type person and place by their folded name (`entity_key`), in
the same index.db transaction that rewrites the item (`refresh_entities`). Grouping is exact
after folding: "Anna" and "ANNA" are one person, "Anna" and "Anna K." are two; merging is
FR-4.2, not in the MVP. It is derived, like the rest of index.db, and rebuilt from base.

index.db holds no text (Phase 4 plan addition 1): `entity.key` is the SHA-256 of the folded
name, and the name shown is read from base at read time, as the most frequent spelling among
the facts the group still holds (ties go to the first seen). Every row shown is checked
against base first: the item still there, own or external, with no sign of risk, and the
fact still current with the same folded name. A risk-flagged item is never grouped (FR-16.8
carry). Locked items have no facts, and the worker never selects them.

What the api shows is "found by Clear", never the owner's own grouping.
"""

import hashlib
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal, cast

from clear.artifacts import ArtifactStore
from clear.interpret.apply import current_facts
from clear.items import _VISIBLE, Item, ItemStore

EntityKind = Literal["person", "place"]
KINDS: tuple[EntityKind, ...] = ("person", "place")
ENTITIES_LIMIT = 500  # the most names one list gives
# The index_mark set once every indexed item's people and places were grouped (indexer
# regroup_all). Until then an empty list is not "nobody": the api says it is catching up.
GROUPED_MARK = "entities"
_IN_CHUNK = 500  # ids per IN (...) list, well under SQLite's variable limit


def entity_key(value: str) -> str:
    """The name as it is grouped: NFKC (so Arabic presentation forms and full-width letters
    become the usual ones), casefolded, runs of white space made one space, and punctuation
    around it taken off ("Anna," is "anna"; "Anna K." is "anna k")."""
    s = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    start, end = 0, len(s)
    while start < end and (s[start].isspace() or unicodedata.category(s[start])[0] == "P"):
        start += 1
    while end > start and (s[end - 1].isspace() or unicodedata.category(s[end - 1])[0] == "P"):
        end -= 1
    return s[start:end]


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _spelling(value: str) -> str:
    """The fact's own spelling, with white space tidied: what a name is chosen from."""
    return " ".join(value.split())


def has_tables(index: sqlite3.Connection) -> bool:
    """False until the worker has migrated index.db to the entity tables (the api may start
    first, after an upgrade)."""
    row = index.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'entity_item'"
    ).fetchone()
    return row is not None


def grouped(index: sqlite3.Connection) -> bool:
    """True once the worker has made the entity tables and grouped every indexed item (after
    an upgrade, the api may answer before either: Review M1)."""
    if not has_tables(index):
        return False
    row = index.execute("SELECT 1 FROM index_mark WHERE name = ?", (GROUPED_MARK,)).fetchone()
    return row is not None


def _risky(holdings: sqlite3.Connection, item_id: str) -> bool:
    row = holdings.execute(
        "SELECT 1 FROM item_flag WHERE item_id = ? AND kind = 'risk' LIMIT 1", (item_id,)
    ).fetchone()
    return row is not None


def _groupable(holdings: sqlite3.Connection, ids: Iterable[str]) -> dict[str, str]:
    """Of `ids`, the items that may be grouped now, with when each happened (captured_at):
    visible, own or external, and with no sign of risk."""
    out: dict[str, str] = {}
    wanted = sorted(set(ids))
    for start in range(0, len(wanted), _IN_CHUNK):
        chunk = wanted[start : start + _IN_CHUNK]
        marks = ",".join("?" for _ in chunk)
        for r in holdings.execute(
            f"SELECT i.id, i.captured_at FROM item i WHERE i.id IN ({marks}) "  # noqa: S608
            f"AND i.layer IN ('own', 'external') AND {_VISIBLE} AND NOT EXISTS "
            "(SELECT 1 FROM item_flag f WHERE f.item_id = i.id AND f.kind = 'risk')",
            chunk,
        ):
            out[str(r[0])] = str(r[1])
    return out


# --- the worker's side -------------------------------------------------------------------------


def _prune(index: sqlite3.Connection, entity_ids: Iterable[int]) -> int:
    """Delete the entities of `entity_ids` that have no item left; returns how many."""
    gone = 0
    for eid in set(entity_ids):
        gone += index.execute(
            "DELETE FROM entity WHERE id = ? AND NOT EXISTS "
            "(SELECT 1 FROM entity_item WHERE entity_id = ?)",
            (eid, eid),
        ).rowcount
    return gone


def _item_entities(index: sqlite3.Connection, item_id: str) -> list[int]:
    return [
        int(r[0])
        for r in index.execute("SELECT entity_id FROM entity_item WHERE item_id = ?", (item_id,))
    ]


def refresh_entities(index: sqlite3.Connection, holdings: sqlite3.Connection, item_id: str) -> None:
    """Group the item's current people and places again, from base. Runs inside the caller's
    write transaction on index.db (index_cycle's, for that item), so readers see the old
    groups or the new, never a half. A person or place the item kept keeps its id; one with
    no item left is deleted."""
    if not index.in_transaction:
        raise RuntimeError("refresh_entities runs inside the caller's write transaction")
    before = _item_entities(index, item_id)
    index.execute("DELETE FROM entity_item WHERE item_id = ?", (item_id,))
    when = _groupable(holdings, [item_id]).get(item_id)
    if when is not None:
        for f in current_facts(holdings, item_id):
            if f["type"] not in KINDS:
                continue
            key = entity_key(str(f["value"]))
            if not key:
                continue
            index.execute(
                "INSERT INTO entity (kind, key) VALUES (?, ?) ON CONFLICT (kind, key) DO NOTHING",
                (f["type"], _digest(key)),
            )
            eid = index.execute(
                "SELECT id FROM entity WHERE kind = ? AND key = ?", (f["type"], _digest(key))
            ).fetchone()[0]
            index.execute(
                "INSERT OR IGNORE INTO entity_item (entity_id, item_id, fact_id, happened_at) "
                "VALUES (?, ?, ?, ?)",
                (eid, item_id, f["id"], when),
            )
    _prune(index, before)


def forget_entities(index: sqlite3.Connection, item_id: str) -> int:
    """The item leaves every group; a group left empty is deleted. Returns the rows removed.
    Inside the caller's write transaction."""
    if not index.in_transaction:
        raise RuntimeError("forget_entities runs inside the caller's write transaction")
    before = _item_entities(index, item_id)
    n = index.execute("DELETE FROM entity_item WHERE item_id = ?", (item_id,)).rowcount
    return n + _prune(index, before)


def forget_strays(index: sqlite3.Connection, known: set[str]) -> int:
    """Rows of items not in `known` (the indexed items), and entities with no item: the daily
    check's part. Inside the caller's write transaction."""
    stray = [
        r[0] for r in index.execute("SELECT DISTINCT item_id FROM entity_item") if r[0] not in known
    ]
    n = 0
    for item_id in stray:
        n += forget_entities(index, item_id)
    n += index.execute(
        "DELETE FROM entity WHERE NOT EXISTS "
        "(SELECT 1 FROM entity_item ei WHERE ei.entity_id = entity.id)"
    ).rowcount
    return n


# --- the api's side ----------------------------------------------------------------------------


@dataclass(frozen=True)
class EntityOut:
    id: int
    kind: EntityKind
    name: str
    items: int


@dataclass(frozen=True)
class HistoryRow:
    item: Item
    fact_id: str
    happened_at: str


@dataclass
class _Group:
    id: int
    kind: EntityKind
    # (when it happened, fact id, item id, spelling) of each row that stands in base now
    facts: list[tuple[str, str, str, str]] = field(default_factory=list)

    def name(self) -> str:
        seen = sorted(self.facts)
        counts = Counter(spelling for *_, spelling in seen)
        first: dict[str, int] = {}
        for n, (*_, spelling) in enumerate(seen):
            first.setdefault(spelling, n)
        return min(counts, key=lambda s: (-counts[s], first[s]))

    def out(self) -> EntityOut:
        return EntityOut(self.id, self.kind, self.name(), len({f[2] for f in self.facts}))


def _groups(
    index: sqlite3.Connection,
    holdings: sqlite3.Connection,
    *,
    kind: EntityKind | None = None,
    entity_id: int | None = None,
) -> list[_Group]:
    """The groups as base holds them now: each row checked against base, a group with no row
    left dropped."""
    if not has_tables(index):
        return []
    where: list[str] = []
    args: list[object] = []
    if kind is not None:
        where.append("e.kind = ?")
        args.append(kind)
    if entity_id is not None:
        where.append("e.id = ?")
        args.append(entity_id)
    rows = index.execute(
        "SELECT e.id, e.kind, e.key, ei.item_id, ei.fact_id FROM entity e "  # noqa: S608
        "JOIN entity_item ei ON ei.entity_id = e.id"
        + (" WHERE " + " AND ".join(where) if where else "")
        + " ORDER BY e.id, ei.fact_id",
        args,
    ).fetchall()
    when = _groupable(holdings, (str(r[3]) for r in rows))
    facts: dict[str, dict[str, sqlite3.Row]] = {}
    groups: dict[int, _Group] = {}
    for eid, ekind, key, item_id, fact_id in rows:
        if item_id not in when:
            continue  # gone, pending, locked or flagged since it was grouped
        if item_id not in facts:
            facts[item_id] = {f["id"]: f for f in current_facts(holdings, item_id)}
        f = facts[item_id].get(fact_id)
        if f is None or f["type"] != ekind or _digest(entity_key(str(f["value"]))) != key:
            continue  # the fact is no longer current, or no longer this name
        g = groups.setdefault(int(eid), _Group(int(eid), cast(EntityKind, ekind)))
        g.facts.append((when[item_id], str(fact_id), str(item_id), _spelling(str(f["value"]))))
    return list(groups.values())


def list_entities(
    index: sqlite3.Connection,
    holdings: sqlite3.Connection,
    *,
    kind: str | None,
    q: str | None,
    limit: int,
) -> list[EntityOut]:
    """People and places, the most mentioned first, then by name. `q` keeps those whose
    folded name holds the folded words typed (it is matched in code, never as SQL)."""
    wanted: EntityKind | None = None
    if kind is not None:
        if kind not in KINDS:
            return []
        wanted = kind
    needle = entity_key(q) if q else ""
    if q and not needle:
        return []  # only punctuation or spaces typed: no name holds that, never "everyone"
    out = [g.out() for g in _groups(index, holdings, kind=wanted)]
    if needle:
        out = [e for e in out if needle in entity_key(e.name)]
    out.sort(key=lambda e: (-e.items, entity_key(e.name), e.id))
    return out[: max(0, min(limit, ENTITIES_LIMIT))]


def get_entity(
    index: sqlite3.Connection, holdings: sqlite3.Connection, entity_id: int
) -> EntityOut | None:
    """One person or place, or None if it is gone or no row of it stands in base now."""
    found = _groups(index, holdings, entity_id=entity_id)
    return found[0].out() if found else None


def entity_history(
    index: sqlite3.Connection, holdings: sqlite3.Connection, entity_id: int
) -> list[HistoryRow]:
    """FR-4.4: the items that mention the person or place, in the order they happened
    (captured_at, then id), one row per item with its first mention."""
    found = _groups(index, holdings, entity_id=entity_id)
    if not found:
        return []
    store = ItemStore(holdings, cast(ArtifactStore, None))
    rows: dict[str, HistoryRow] = {}
    for happened, fact_id, item_id, _ in sorted(found[0].facts):
        if item_id in rows:
            continue
        item = store.get(item_id)
        if item is not None:
            rows[item_id] = HistoryRow(item=item, fact_id=fact_id, happened_at=happened)
    return sorted(rows.values(), key=lambda r: (r.happened_at, r.item.id))


def entities_of_item(
    index: sqlite3.Connection, holdings: sqlite3.Connection, item_id: str
) -> dict[str, int]:
    """The item's person and place facts, each with the id of its group: for the item page's
    links. Checked against base like every other read."""
    if not has_tables(index):
        return {}
    rows = index.execute(
        "SELECT ei.fact_id, e.id, e.kind, e.key FROM entity_item ei "
        "JOIN entity e ON e.id = ei.entity_id WHERE ei.item_id = ?",
        (item_id,),
    ).fetchall()
    if not rows or item_id not in _groupable(holdings, [item_id]):
        return {}
    facts = {f["id"]: f for f in current_facts(holdings, item_id)}
    out: dict[str, int] = {}
    for fact_id, eid, ekind, key in rows:
        f = facts.get(fact_id)
        if f is not None and f["type"] == ekind and _digest(entity_key(str(f["value"]))) == key:
            out[str(fact_id)] = int(eid)
    return out
