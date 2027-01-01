"""The action-space gate (FR-18): proposed actions become actions, by code, with no model call.

Each cycle reads only the items whose interpretation changed since the mark `actions.since` in
ops (NFR-9.3), plus every item of an action whose proposal is no longer current, and every item
with a sign of risk that still has actions showing (FR-16.8: withheld, kept). Locked, pending
and risk-flagged items are never gated: the layer filter, `layer != 'locked'`, `_VISIBLE` and
the indexer's risk check. Facts and proposed actions are read only through
`clear.interpret.apply` (`current_facts`, `current_action_proposals`, `current_readings`).

Per item, one `write_tx`: for each current proposed action, the evidence, the kind by the
ordered rules (`rules.classify`), and an upsert by `key` (the item and the folded quote, so the
row survives re-derivation). The gate writes only its own columns; the owner's columns, the
state once the owner has decided, and `notified_on` are never touched (Review Focus 2). Every
row it makes, changes or removes gets a `change` row (mechanism code) naming the proposal.
"""

import hashlib
import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from clear.actions import store
from clear.actions.rules import Evidence, Kind, Verdict, classify, external, underlying_kind
from clear.actions.words import fold
from clear.audit import AuditLog
from clear.db import write_tx
from clear.interpret.apply import (
    current_action_proposals,
    current_facts,
    current_readings,
    proposed_actions_by_id,
)
from clear.items import _VISIBLE

ACTOR = "worker"
PURPOSE = "actions"
LEFT_REASON = "the reading it came from was undone"  # FR-18.6
K_SINCE = "actions.since"  # ops setting: [changed_at, item_id] of the last item gated
K_RECHECKED = "actions.rechecked"  # ops setting: the local day of the last daily recheck

# Never locked, pending or risk-flagged; the same risk check the indexer makes.
_SELECTABLE = (
    "i.layer IN ('own', 'external') AND i.layer != 'locked' AND "  # noqa: S608 - constant
    + _VISIBLE
    + " AND NOT EXISTS (SELECT 1 FROM item_flag f WHERE f.item_id = i.id AND f.kind = 'risk')"
)
_GATE_COLUMNS = (
    "proposed_action_id",
    "kind",
    "rule",
    "rule_words",
    "source_version",
    "due_on",
    "ends_on",
    "trigger_on",
)
# Columns only the owner writes (through the api): any of them set means a decision to keep.
_OWNER_COLUMNS = (
    "kind_override",
    "next_action",
    "trigger",
    "owner_trigger_on",
    "deferred_to",
    "outcome",
    "reason",
    "closed_at",
)


@dataclass(frozen=True)
class GateReport:
    """Counts for the run record only; never shown on a surface (FR-20.34)."""

    items: int
    created: int
    updated: int
    withdrawn: int
    left: int
    late: int

    def did_anything(self) -> bool:
        return bool(self.created or self.updated or self.withdrawn or self.left)


@dataclass
class _Counts:
    items: int = 0
    created: int = 0
    updated: int = 0
    withdrawn: int = 0
    left: int = 0

    def report(self, late: int) -> GateReport:
        return GateReport(self.items, self.created, self.updated, self.withdrawn, self.left, late)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _key(item_id: str, quote: str) -> str:
    return hashlib.sha256(f"{item_id}\n{fold(quote)}".encode()).hexdigest()


def _change(
    conn: sqlite3.Connection, op: str, item_id: str, proposal_id: str | None, at: str
) -> None:
    conn.execute(
        "INSERT INTO change (id, at, actor, op, item_id, mechanism, proposal_id, digest) "
        "VALUES (?, ?, ?, ?, ?, 'code', ?, NULL)",
        (str(uuid.uuid7()), at, ACTOR, op, item_id, proposal_id),
    )


def _touched(row: sqlite3.Row) -> bool:
    """Whether the owner has written anything on the row: then it is never deleted."""
    return (
        row["promoted_by"] == "owner"
        or row["next_state"] != "proposed"
        or any(row[c] is not None for c in _OWNER_COLUMNS)
    )


def _state_decided(row: sqlite3.Row) -> bool:
    """Whether the owner has decided the row's state: then the gate never changes it."""
    return (
        row["promoted_by"] == "owner"
        or row["next_state"] != "proposed"
        or row["outcome"] is not None
        or row["deferred_to"] is not None
        or row["owner_trigger_on"] is not None
        or row["state"] == "closed"
    )


# --- marks -----------------------------------------------------------------------------------


def _setting(ops: sqlite3.Connection, key: str) -> object:
    row = ops.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    return None if row is None else json.loads(row[0])


def _set_setting(ops: sqlite3.Connection, key: str, value: object) -> None:
    with write_tx(ops):
        ops.execute(
            "INSERT INTO setting (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )


def _mark(ops: sqlite3.Connection) -> tuple[str, str]:
    value = _setting(ops, K_SINCE)
    if isinstance(value, list) and len(value) == 2 and all(isinstance(v, str) for v in value):
        return value[0], value[1]
    return "", ""


# --- which items -----------------------------------------------------------------------------


def _changed(holdings: sqlite3.Connection, mark: tuple[str, str], limit: int) -> list[sqlite3.Row]:
    """Selectable items whose newest proposal or interpretation state is after the mark, oldest
    change first, at most `limit`."""
    at, after = mark
    return holdings.execute(
        "WITH changed (item_id, at) AS (SELECT item_id, max(at) FROM ("  # noqa: S608 - constant
        "SELECT item_id, created_at AS at FROM proposal WHERE created_at >= ? "
        "UNION ALL SELECT item_id, updated_at FROM interpret_state WHERE updated_at >= ?) "
        "GROUP BY item_id) "
        "SELECT c.item_id, c.at FROM changed c JOIN item i ON i.id = c.item_id "
        f"WHERE (c.at > ? OR (c.at = ? AND c.item_id > ?)) AND {_SELECTABLE} "
        "ORDER BY c.at, c.item_id LIMIT ?",
        (at, at, at, at, after, limit),
    ).fetchall()


def _stale(holdings: sqlite3.Connection) -> list[str]:
    """Selectable items with an action resting on a proposal no longer applied."""
    return [
        r[0]
        for r in holdings.execute(
            "SELECT DISTINCT a.item_id FROM action a JOIN item i ON i.id = a.item_id "  # noqa: S608
            "LEFT JOIN proposal p ON p.id = a.source_version "
            "WHERE a.proposed_action_id IS NOT NULL AND (p.id IS NULL OR p.status != 'applied') "
            f"AND {_SELECTABLE} ORDER BY a.item_id"
        )
    ]


def _risky(holdings: sqlite3.Connection) -> list[str]:
    """Items with a sign of risk that still have an action showing, or are still a source."""
    return [
        r[0]
        for r in holdings.execute(
            "SELECT item_id FROM action WHERE state != 'withheld' "
            "UNION SELECT item_id FROM action_source "
            "INTERSECT SELECT item_id FROM item_flag WHERE kind = 'risk' ORDER BY 1"
        )
    ]


# --- one item --------------------------------------------------------------------------------


def _evidence(pa: sqlite3.Row, quote: str) -> Evidence:
    options = json.loads(pa["options"]) if pa["options"] else []
    return Evidence(
        quote=quote,
        action=pa["action"],
        trigger=pa["trigger"],
        trigger_on=pa["trigger_on"],
        due_on=pa["due_on"],
        consequence=pa["consequence"],
        owed_by=pa["owed_by"],
        other_party=pa["other_party"],
        set_by_other=bool(pa["set_by_other"]),
        gated=bool(pa["gated"]),
        options=tuple(str(o) for o in options),
        language=pa["language"],
        ends_on=pa["ends_on"],
    )


def _entry(
    e: Evidence, v: Verdict, *, flag: bool, backed: bool, first_seen: str
) -> tuple[str, Literal["external_rule"] | None]:
    """The state a verdict gives, and who promoted it (FR-18.2, FR-18.3, FR-18.5, FR-18.11).
    `first_seen`: the local day the gate first saw the action (review I3)."""
    if v.enters == "waiting_gate":
        return "waiting_gate", None
    if v.enters == "wish":
        return "wish", None
    if external(e, v, instruction_flag=flag, date_fact_backed=backed, first_seen=first_seen):
        return "open", "external_rule"
    return "proposed", None


def _release(conn: sqlite3.Connection, action_id: str, at: str) -> list[str]:
    """Drop the other items' source rows of an action going out of view; they are gated again
    in this cycle, so each gets its own action (FR-18.4)."""
    items = [
        r[0]
        for r in conn.execute("SELECT item_id FROM action_source WHERE action_id = ?", (action_id,))
    ]
    conn.execute("DELETE FROM action_source WHERE action_id = ?", (action_id,))
    for item_id in items:
        _change(conn, "action.unsource", item_id, None, at)
    return items


def _duplicate(conn: sqlite3.Connection, item_id: str, e: Evidence) -> str | None:
    """An action of another item with the same due day and the same folded action text
    (FR-18.4, plan addition 8), whatever the owner has decided on it: a duplicate of an action
    the owner closed stays its source and never comes back on its own (review I1). Withheld and
    left actions release their sources, so they are no candidates."""
    if e.action is None or e.due_on is None:
        return None
    want = fold(e.action)
    for cand in conn.execute(
        "SELECT id, item_id, proposed_action_id FROM action WHERE item_id != ? AND due_on = ? "
        "AND state NOT IN ('withheld', 'left') AND proposed_action_id IS NOT NULL ORDER BY id",
        (item_id, e.due_on),
    ).fetchall():
        for pa in current_action_proposals(conn, cand["item_id"]):
            if (
                pa["id"] == cand["proposed_action_id"]
                and pa["action"]
                and fold(pa["action"]) == want
            ):
                return str(cand["id"])
    return None


class _Item:
    """The gate's work on one item, inside the caller's write transaction."""

    def __init__(
        self, conn: sqlite3.Connection, item_id: str, at: str, counts: _Counts, tz: str
    ) -> None:
        self.conn, self.item_id, self.at, self.counts, self.tz = conn, item_id, at, counts, tz
        self.today = store.local_day(at, tz)
        self.released: list[str] = []
        self.changed = False

    def change(self, op: str, proposal_id: str | None) -> None:
        _change(self.conn, op, self.item_id, proposal_id, self.at)
        self.changed = True

    def insert(
        self, pa: sqlite3.Row, key: str, e: Evidence, v: Verdict, state: str, by: str | None
    ) -> None:
        kind: Kind = v.kind if v.kind is not None else underlying_kind(e)
        self.conn.execute(
            "INSERT INTO action (id, item_id, key, proposed_action_id, kind, rule, rule_words, "
            "source_version, state, promoted_by, due_on, ends_on, trigger_on, next_state, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'proposed',?,?)",
            (
                str(uuid.uuid7()),
                self.item_id,
                key,
                pa["id"],
                kind,
                v.rule,
                json.dumps(list(v.words), ensure_ascii=False),
                pa["proposal_id"],
                state,
                by,
                pa["due_on"],
                pa["ends_on"],
                pa["trigger_on"],
                self.at,
                self.at,
            ),
        )
        self.change("action.enter" if state == "open" else "action.propose", pa["proposal_id"])
        self.counts.created += 1

    def remove(self, row: sqlite3.Row, proposal_id: str | None) -> None:
        """Only ever a proposal, with nothing of the owner's on it: deleted."""
        self.released += _release(self.conn, row["id"], self.at)
        self.conn.execute("DELETE FROM action WHERE id = ?", (row["id"],))
        self.change("action.withdraw", proposal_id)
        self.counts.withdrawn += 1

    def detach(self, row: sqlite3.Row) -> None:
        """A row the owner closed whose words may be any of several new actions (review I4):
        it keeps its state and outcome and rests on no proposal; the new ones ask first (the
        closed-day safeguard)."""
        if row["proposed_action_id"] is None:
            return
        self.conn.execute(
            "UPDATE action SET proposed_action_id = NULL, updated_at = ?, version = version + 1 "
            "WHERE id = ?",
            (self.at, row["id"]),
        )
        self.change("action.detach", row["source_version"])
        self.counts.updated += 1

    def leave(self, row: sqlite3.Row) -> None:
        """Its proposal is gone: deleted if nothing of the owner's is on it, else 'left' with
        the reason, outcome and the owner's own reason kept (FR-18.6: nothing deleted)."""
        if row["proposed_action_id"] is None and row["outcome"] is not None:
            return  # detached and closed by the owner (review I5): it stays as it is
        if not _touched(row):
            self.remove(row, row["source_version"])
            return
        if row["state"] == "left":
            return
        self.released += _release(self.conn, row["id"], self.at)
        self.conn.execute(
            "UPDATE action SET state = 'left', proposed_action_id = NULL, "
            "reason = coalesce(reason, ?), updated_at = ?, version = version + 1 WHERE id = ?",
            (LEFT_REASON, self.at, row["id"]),
        )
        self.change("action.leave", row["source_version"])
        self.counts.left += 1

    def refresh(
        self,
        row: sqlite3.Row,
        pa: sqlite3.Row,
        key: str,
        e: Evidence,
        v: Verdict,
        flag: bool,
        backed: bool,
        closed_days: set[str | None],
    ) -> None:
        """The gate's columns from the current proposal; `key` is new when the row is taken
        over by the same obligation in other words (review I2). The owner's columns and
        `notified_on` are never written."""
        if row["state"] == "withheld":
            return  # a sign of risk never goes; withheld stays withheld (FR-16.8)
        if v.enters == "no" and not _touched(row):
            self.remove(row, pa["proposal_id"])
            return
        kind: Kind = v.kind if v.kind is not None else underlying_kind(e)
        # The date condition is for entering (review I3): one that entered on its own stays
        # open once its day has passed, and becomes late.
        entered = row["state"] == "open" and row["promoted_by"] == "external_rule"
        first_seen = "" if entered else self.today
        new: dict[str, object] = {
            "key": key,
            "proposed_action_id": pa["id"],
            "kind": kind,
            "rule": v.rule,
            "rule_words": json.dumps(list(v.words), ensure_ascii=False),
            "source_version": pa["proposal_id"],
            "due_on": pa["due_on"],
            "ends_on": pa["ends_on"],
            "trigger_on": pa["trigger_on"],
        }
        op = "action.update"
        if row["state"] == "left":  # the reading came back (a revert undone by a reinterpret)
            if row["outcome"] is not None:
                new["state"] = "closed"
            elif row["promoted_by"] == "owner" or row["next_state"] != "proposed":
                new["state"] = "open"  # accepted or replaced: the owner's yes (review M4)
            elif _state_decided(row):
                new["state"] = "proposed"
            else:
                new["state"], new["promoted_by"] = _entry(
                    e, v, flag=flag, backed=backed, first_seen=first_seen
                )
            if row["reason"] == LEFT_REASON:
                new["reason"] = None
            op = "action.return"
        elif not _state_decided(row) and v.enters != "no":
            new["state"], new["promoted_by"] = _entry(
                e, v, flag=flag, backed=backed, first_seen=first_seen
            )
            if new["state"] == "open" and not entered and e.due_on in closed_days:
                new["state"], new["promoted_by"] = "proposed", None  # review I5: every pass
        diff = {c: val for c, val in new.items() if row[c] != val}
        if not diff:
            return
        if op == "action.update" and "state" in diff:
            op = "action.enter" if diff["state"] == "open" else "action.state"
        sets = ", ".join(f"{c} = ?" for c in diff)
        self.conn.execute(
            f"UPDATE action SET {sets}, updated_at = ?, version = version + 1 WHERE id = ?",  # noqa: S608
            (*diff.values(), self.at, row["id"]),
        )
        self.change(op, pa["proposal_id"])
        self.counts.updated += 1


_Found = tuple[sqlite3.Row, str, Evidence]  # a new proposed action, its words, its evidence


def _same_words(o: sqlite3.Row, pa: sqlite3.Row, quote: str) -> bool:
    """Overlapping spans in the same source, or, across two readings of a photo or scan (a
    re-read makes a new reading), the one quote's words inside the other's."""
    if (
        o["reading_id"] == pa["reading_id"]
        and o["span_start"] < pa["span_end"]
        and pa["span_start"] < o["span_end"]
    ):
        return True
    old_q, new_q = fold(o["quote"] or ""), fold(quote)
    short, long = sorted((old_q, new_q), key=len)
    return bool(short and short in long and 2 * len(short) >= len(long))  # half its length


def _same_step(o: sqlite3.Row, e: Evidence) -> bool:
    return bool(o["action"] and e.action and fold(o["action"]) == fold(e.action))


def _quote_of(pa: sqlite3.Row, text: str | None, readings: dict[str, str]) -> str:
    source = text if pa["reading_id"] is None else readings.get(pa["reading_id"])
    return (source or "")[pa["span_start"] : pa["span_end"]]


def _pairs(
    spare: list[sqlite3.Row], old: dict[str, sqlite3.Row], found: list[_Found]
) -> tuple[dict[int, sqlite3.Row], set[str]]:
    """Pair existing rows the new words no longer name with new proposed actions that are the
    same obligation in other words (review I2, I4), tier by tier across all pairs: the same
    words, then the same step and due day, then the same step, then the due day alone. Within
    a tier a pair is taken only when it is the one candidate of both its row and its action,
    so nothing ambiguous is matched. Returns {index in `found`: row}, and the ids of rows left
    unpaired although some new action could have matched them."""

    def prior(r: sqlite3.Row) -> sqlite3.Row | None:
        return old.get(r["proposed_action_id"] or "")

    def words(r: sqlite3.Row, f: _Found) -> bool:
        o = prior(r)
        return o is not None and _same_words(o, f[0], f[1])

    def step_day(r: sqlite3.Row, f: _Found) -> bool:
        o = prior(r)
        return o is not None and _same_step(o, f[2]) and r["due_on"] == f[2].due_on

    def step(r: sqlite3.Row, f: _Found) -> bool:
        o = prior(r)
        return o is not None and _same_step(o, f[2])

    def day(r: sqlite3.Row, f: _Found) -> bool:
        return f[2].due_on is not None and r["due_on"] == f[2].due_on

    rows = {str(r["id"]): r for r in spare}
    todo = set(range(len(found)))
    paired: dict[int, sqlite3.Row] = {}
    could: set[str] = set()
    for tier in (words, step_day, step, day):
        while True:
            cands = [(i, rid) for i in todo for rid, r in rows.items() if tier(r, found[i])]
            could |= {rid for _, rid in cands}
            unique = [
                (i, rid)
                for i, rid in cands
                if sum(c[0] == i for c in cands) == 1 and sum(c[1] == rid for c in cands) == 1
            ]
            if not unique:
                break
            for i, rid in unique:
                paired[i] = rows.pop(rid)
                todo.discard(i)
    return paired, could - {str(r["id"]) for r in paired.values()}


def _gate_item(
    conn: sqlite3.Connection,
    audit: AuditLog,
    item_id: str,
    at: str,
    counts: _Counts,
    tz: str,
) -> list[str]:
    """Gate one item in one write transaction. Returns the items released as sources, to gate
    in the same cycle."""
    with write_tx(conn):
        item = conn.execute(
            "SELECT i.id, o.text FROM item i JOIN original o ON o.item_id = i.id "  # noqa: S608
            f"WHERE i.id = ? AND {_SELECTABLE}",
            (item_id,),
        ).fetchone()
        if item is None:
            return []  # gone, pending, locked or flagged since it was selected
        work = _Item(conn, item_id, at, counts, tz)
        existing = {
            r["key"]: r for r in conn.execute("SELECT * FROM action WHERE item_id = ?", (item_id,))
        }
        was_source = {
            r[0]
            for r in conn.execute(
                "SELECT action_id FROM action_source WHERE item_id = ?", (item_id,)
            )
        }
        proposed = current_action_proposals(conn, item_id)
        fact_days: set[str] = set()
        readings: dict[str, str] = {}
        flag = False
        if proposed:
            fact_days = {
                str(f["iso_date"])
                for f in current_facts(conn, item_id)
                if f["type"] == "date" and f["iso_date"]
            }
            if any(pa["reading_id"] for pa in proposed):
                readings = {str(r["id"]): str(r["text"]) for r in current_readings(conn, item_id)}
            flag = (
                conn.execute(
                    "SELECT 1 FROM item_flag WHERE item_id = ? AND kind = 'instruction_attempt'",
                    (item_id,),
                ).fetchone()
                is not None
            )
        # Each current proposed action once, by its words.
        found: list[tuple[sqlite3.Row, str, Evidence, Verdict, bool]] = []
        keys: set[str] = set()
        for pa in proposed:
            source = item["text"] if pa["reading_id"] is None else readings.get(pa["reading_id"])
            if source is None:
                continue
            quote = source[pa["span_start"] : pa["span_end"]]
            key = _key(item_id, quote)
            if key in keys:
                continue  # the same words twice: the first proposal of them stands
            keys.add(key)
            e = _evidence(pa, quote)
            backed = e.due_on is not None and e.due_on in fact_days
            found.append((pa, key, e, classify(e), backed))
        # The same words: the same row. Other words for the same obligation take over an
        # existing row the words no longer name, before anything leaves or is made (review I2,
        # I4: pair by pair across all of them, never first come).
        taken: dict[str, sqlite3.Row] = {k: existing[k] for k in keys if k in existing}
        spare = [r for k, r in existing.items() if k not in keys and r["state"] != "withheld"]
        old = proposed_actions_by_id(
            conn, [str(r["proposed_action_id"]) for r in spare if r["proposed_action_id"]]
        )
        unpaired = [(i, f) for i, f in enumerate(found) if f[1] not in taken]
        paired, ambiguous = _pairs(
            spare,
            old,
            [(pa, _quote_of(pa, item["text"], readings), e) for _, (pa, _, e, _, _) in unpaired],
        )
        for j, match in paired.items():
            taken[unpaired[j][1][1]] = match
        spare = [r for r in spare if all(r["id"] != p["id"] for p in paired.values())]
        merged: set[str] = set()
        closed_days = {r["due_on"] for r in existing.values() if r["outcome"] is not None}
        for pa, key, e, v, backed in found:
            row = taken.get(key)
            if row is not None:
                work.refresh(row, pa, key, e, v, flag, backed, closed_days)
                continue
            if v.enters == "no":
                continue
            if v.kind is not None and (dup := _duplicate(conn, item_id, e)) is not None:
                merged.add(dup)
                if dup not in was_source:
                    conn.execute(
                        "INSERT INTO action_source (action_id, item_id) VALUES (?, ?)",
                        (dup, item_id),
                    )
                    work.change("action.source", pa["proposal_id"])
                    counts.updated += 1
                continue
            state, by = _entry(e, v, flag=flag, backed=backed, first_seen=work.today)
            if state == "open" and e.due_on in closed_days:
                state, by = "proposed", None  # the owner closed one due that day: ask first
            work.insert(pa, key, e, v, state, by)
        for row in spare:
            if str(row["id"]) in ambiguous and row["outcome"] is not None:
                work.detach(row)  # closed by the owner, and it may be any of them: stays closed
            else:
                work.leave(row)
        for action_id in sorted(was_source - merged):
            conn.execute(
                "DELETE FROM action_source WHERE action_id = ? AND item_id = ?",
                (action_id, item_id),
            )
            work.change("action.unsource", None)
            counts.updated += 1
    if work.changed:
        audit.append(actor=ACTOR, purpose=PURPOSE, op="actions.gate", item_id=item_id)
    return work.released


def _withhold(
    conn: sqlite3.Connection, audit: AuditLog, item_id: str, at: str, counts: _Counts
) -> list[str]:
    """A sign of risk raised later: every action of the item is withheld, hidden everywhere and
    kept, and the item is no longer a source (FR-16.8)."""
    released: list[str] = []
    with write_tx(conn):
        rows = conn.execute(
            "SELECT id, source_version FROM action WHERE item_id = ? AND state != 'withheld' "
            "ORDER BY id",
            (item_id,),
        ).fetchall()
        for r in rows:
            released += _release(conn, r["id"], at)
            conn.execute(
                "UPDATE action SET state = 'withheld', updated_at = ?, version = version + 1 "
                "WHERE id = ?",
                (at, r["id"]),
            )
            _change(conn, "action.withhold", item_id, r["source_version"], at)
            counts.withdrawn += 1
        sources = conn.execute("DELETE FROM action_source WHERE item_id = ?", (item_id,)).rowcount
        if sources:
            _change(conn, "action.unsource", item_id, None, at)
    if rows or sources:
        audit.append(actor=ACTOR, purpose=PURPOSE, op="actions.withhold", item_id=item_id)
    return released


def _late(holdings: sqlite3.Connection, now: datetime, tz: str) -> int:
    today = store.local_today(now, tz)
    rows = holdings.execute(
        "SELECT * FROM action WHERE state = 'open' AND due_on IS NOT NULL AND due_on < ?",
        (today.isoformat(),),
    ).fetchall()
    return sum(store.is_late(r, today) for r in rows)


def _run(
    holdings: sqlite3.Connection,
    audit: AuditLog,
    item_ids: list[str],
    at: str,
    counts: _Counts,
    tz: str,
) -> None:
    done: set[str] = set()
    queue = list(item_ids)
    while queue:
        item_id = queue.pop(0)
        if item_id in done:
            continue
        done.add(item_id)
        queue += _gate_item(holdings, audit, item_id, at, counts, tz)
    counts.items += len(done)


def _withhold_all(
    holdings: sqlite3.Connection, audit: AuditLog, at: str, counts: _Counts
) -> list[str]:
    released: list[str] = []
    for item_id in _risky(holdings):
        released += _withhold(holdings, audit, item_id, at, counts)
        counts.items += 1
    return released


def gate_cycle(
    holdings: sqlite3.Connection,
    ops: sqlite3.Connection,
    audit: AuditLog,
    now: datetime,
    tz: str,
    *,
    limit: int = 50,
) -> GateReport:
    """One gate cycle: withhold what a sign of risk now covers, then gate at most `limit`
    changed items and every item of an action whose proposal is gone, and move the mark."""
    at = _stamp(now)
    counts = _Counts()
    released = _withhold_all(holdings, audit, at, counts)
    changed = _changed(holdings, _mark(ops), limit)
    ids = [str(r["item_id"]) for r in changed]
    _run(
        holdings,
        audit,
        [*ids, *(i for i in _stale(holdings) if i not in ids), *released],
        at,
        counts,
        tz,
    )
    if changed:
        _set_setting(ops, K_SINCE, [str(changed[-1]["at"]), str(changed[-1]["item_id"])])
    return counts.report(_late(holdings, now, tz))


def recheck_all(
    holdings: sqlite3.Connection, ops: sqlite3.Connection, audit: AuditLog, now: datetime, tz: str
) -> GateReport:
    """Once a local day: gate every selectable item with an applied proposal or an action again,
    whatever the mark says (a clock stepped back, a change the mark passed), and count what is
    late in `tz`. Idempotent: an unchanged item writes nothing."""
    at = _stamp(now)
    counts = _Counts()
    released = _withhold_all(holdings, audit, at, counts)
    ids = [
        str(r[0])
        for r in holdings.execute(
            f"SELECT i.id FROM item i WHERE {_SELECTABLE} AND ("  # noqa: S608 - constant
            "EXISTS (SELECT 1 FROM proposal p WHERE p.item_id = i.id AND p.status = 'applied') "
            "OR EXISTS (SELECT 1 FROM action a WHERE a.item_id = i.id)) ORDER BY i.id"
        )
    ]
    _run(holdings, audit, [*ids, *released], at, counts, tz)
    _set_setting(ops, K_RECHECKED, store.local_today(now, tz).isoformat())
    return counts.report(_late(holdings, now, tz))


def rechecked_on(ops: sqlite3.Connection) -> str | None:
    """The local day of the last daily recheck, or None."""
    value = _setting(ops, K_RECHECKED)
    return value if isinstance(value, str) else None


def gate_status(
    holdings: sqlite3.Connection, ops: sqlite3.Connection
) -> Literal["up_to_date", "catching_up"]:
    """'catching_up' while any item waits for the gate; never a count (FR-20.34)."""
    if _changed(holdings, _mark(ops), 1) or _stale(holdings) or _risky(holdings):
        return "catching_up"
    return "up_to_date"
