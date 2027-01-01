"""A small holdings, audit and ops for the gate and the action store (Phase 5 Task 3).

Proposed actions are written through `apply_proposal`, as the worker writes them, so the
gate reads what derive/2 really leaves behind. Every text here is made up (FR-21.10).
"""

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from clear.actions import gate, store
from clear.actions.gate import GateReport
from clear.db import open_db, write_tx
from clear.interpret.apply import revert_proposal
from clear.interpret.points import parse_proposal
from clear.interpret.schemas import DeriveProposal
from clear.layers import Actor
from clear.migrate import migrate
from clear.stores import Store
from tests.unit.test_interpret_apply import Db

NOW = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)
TODAY = date(2027, 1, 5)
OWNER = Actor("owner", "owner")

BILL = "Sähkölasku 84,20 €, eräpäivä 15.1.2027, muistutusmaksu 5 €."
BILL_QUOTE = "Sähkölasku 84,20 €, eräpäivä 15.1.2027"
PASSPORT = "Renew the passport by 1.3.2027, or the trip is off."
GATED = "Kun remontti on valmis, tilaa siivous."
WAITING = "Anna will send the contract."
WISH = "I should learn to play the piano someday."
TAX = "Tax declaration due 30.4.2027."
ERRAND = "Buy milk and eggs."


def act(quote: str, **kw: Any) -> dict[str, Any]:
    return {
        "op": "propose_action",
        "quote": quote,
        "action": "made-up step",
        "owed_by": "me",
        "set_by_other": False,
        "gated": False,
        "confidence": 0.8,
        "language": "en",
    } | kw


def date_fact(quote: str, iso: str) -> dict[str, Any]:
    return {
        "op": "add_fact",
        "type": "date",
        "value": quote,
        "iso_date": iso,
        "quote": quote,
        "confidence": 0.9,
        "language": "fi",
    }


def instruction(quote: str) -> dict[str, Any]:
    return {"op": "flag_instruction_attempt", "quote": quote}


def p2(*ops: dict[str, Any]) -> DeriveProposal:
    return parse_proposal({"vocabulary": "derive/2", "language": "en", "operations": list(ops)})


def bill_ops(**kw: Any) -> list[dict[str, Any]]:
    return [
        date_fact("15.1.2027", "2027-01-15"),
        act(
            BILL_QUOTE,
            action="maksa sähkölasku",
            due_on="2027-01-15",
            consequence="muistutusmaksu 5 €",
            set_by_other=True,
            language="fi",
        )
        | kw,
    ]


@dataclass
class G:
    db: Db
    ops: sqlite3.Connection

    @property
    def conn(self) -> sqlite3.Connection:
        return self.db.conn

    def note(self, text: str, *ops: dict[str, Any], **item: Any) -> str:
        item_id = self.db.item(text, **item)
        if ops:
            self.derive(item_id, text, *ops)
        return item_id

    def derive(
        self,
        item_id: str,
        text: str,
        *ops: dict[str, Any],
        again: bool = False,
        reading_id: str | None = None,
    ) -> str:
        """Apply a derive/2 proposal over `text` (the note, or reading `reading_id`); `again`
        supersedes the item's earlier one (a reinterpret)."""
        got, pid = self.db.apply(
            item_id, p2(*ops), source=text, supersede_before=again, reading_id=reading_id
        )
        assert got == "applied", got
        # As the worker's loop leaves it: the item's interpretation is done.
        with write_tx(self.conn):
            self.conn.execute(
                "INSERT INTO interpret_state (item_id, status, updated_at) VALUES (?, 'done', ?) "
                "ON CONFLICT (item_id) DO UPDATE SET status = 'done', version = version + 1, "
                "updated_at = excluded.updated_at",
                (item_id, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
            )
        return pid

    def revert(self, proposal_id: str) -> None:
        assert revert_proposal(self.conn, self.db.audit, proposal_id, actor="owner")

    def cycle(self, now: datetime = NOW, tz: str = "UTC", limit: int = 50) -> GateReport:
        return gate.gate_cycle(self.conn, self.ops, self.db.audit, now, tz, limit=limit)

    def actions(self, item_id: str | None = None) -> list[sqlite3.Row]:
        if item_id is None:
            return self.conn.execute("SELECT * FROM action ORDER BY id").fetchall()
        return self.conn.execute(
            "SELECT * FROM action WHERE item_id = ? ORDER BY id", (item_id,)
        ).fetchall()

    def one(self, item_id: str) -> sqlite3.Row:
        rows = self.actions(item_id)
        assert len(rows) == 1, [dict(r) for r in rows]
        return rows[0]

    def decide(self, action_id: str, op: str, today: date = TODAY, **kw: Any) -> store.ActionView:
        row = self.conn.execute("SELECT version FROM action WHERE id = ?", (action_id,)).fetchone()
        d = store.Decision(op=op, version=int(row[0]), **kw)  # type: ignore[arg-type]
        return store.decide(self.conn, self.db.audit, action_id, d, OWNER, today)

    def one_view(self, action_id: str) -> store.ActionView:
        view = store.get(self.conn, action_id, TODAY)
        assert view is not None
        return view

    def changes(self, item_id: str) -> list[str]:
        return [
            str(r["op"])
            for r in self.conn.execute(
                "SELECT op FROM change WHERE item_id = ? AND op LIKE 'action.%' ORDER BY id",
                (item_id,),
            )
        ]


def make_g(db: Db, tmp_path: Path) -> G:
    ops = open_db(tmp_path / "ops.db")
    migrate(ops, Store.OPS)
    return G(db, ops)


def new_id() -> str:
    return str(uuid.uuid7())
