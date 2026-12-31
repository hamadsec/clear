"""A made-up install for the search index tests (Phase 4 Task 2): holdings, index, ops and audit
stores, and a mock OpenRouter whose embeddings are deterministic. No test reaches the real
OpenRouter. Every text is made up (FR-21.10)."""

import hashlib
import io
import json
import math
import re
import sqlite3
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.db import open_db, write_tx
from clear.help.route import flag_word_list
from clear.interpret.openrouter import OpenRouter
from clear.interpret.settings import InterpretSettings
from clear.items import Item, ItemStore
from clear.migrate import migrate
from clear.search import indexer, vectors
from clear.search.indexer import IndexReport
from clear.stores import Store
from tests.unit.interpret_helpers import Env, Recorder, make_env

NOW = datetime(2027, 3, 1, 12, 0, tzinfo=UTC)
EARLY = "2000-01-01T00:00:00.000000Z"  # embed_from: every item is newer, so it is embedded
LATE = "2999-01-01T00:00:00.000000Z"  # embed_from: every item is older, so its vectors wait
WORD = re.compile(r"\w+")


def stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def hashed_vector(text: str, size: int = 768) -> list[float]:
    """Each word hashed into one of `size` slots, summed, normalised: shared words are near."""
    v = [0.0] * size
    for w in WORD.findall(text.casefold()):
        v[int(hashlib.sha256(w.encode()).hexdigest(), 16) % size] += 1.0
    if not any(v):
        v[0] = 1.0
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


@dataclass
class Embedder:
    """Answers /embeddings with hashed vectors of `size` numbers, and keeps every text sent."""

    size: int = 768
    sent: list[str] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        texts = body["input"]
        self.sent.extend(texts)
        data = [{"index": i, "embedding": hashed_vector(t, self.size)} for i, t in enumerate(texts)]
        return httpx.Response(
            200,
            json={"data": data, "model": body["model"], "usage": {"prompt_tokens": 10}},
        )


@dataclass
class Idx:
    env: Env
    holdings: sqlite3.Connection
    index: sqlite3.Connection
    store: ItemStore
    index_path: Path
    embedder: Embedder = field(default_factory=Embedder)
    rec: Recorder | None = None

    @property
    def ops(self) -> sqlite3.Connection:
        return self.env.ops

    @property
    def audit(self) -> AuditLog:
        return self.env.audit

    def settings(self, **changes: Any) -> InterpretSettings:
        return self.env.settings(**({"embed_from": LATE} | changes))

    def client(self, s: InterpretSettings | None = None) -> OpenRouter:
        self.rec = Recorder(self.embedder)
        return self.env.client(self.rec, s or self.settings())

    # --- made-up holdings --------------------------------------------------------------

    def note(
        self,
        text: str,
        *,
        layer: str = "own",
        captured: datetime | None = None,
        recorded: datetime | None = None,
        risk: bool = False,
    ) -> str:
        item_id = str(uuid.uuid7())
        rec = recorded or NOW - timedelta(days=1)
        item = Item(
            id=item_id,
            form="text",
            layer=layer,  # type: ignore[arg-type]
            layer_basis="made up",
            layer_confirmed=False,
            origin="capture",
            actor="owner",
            captured_at=stamp(captured or rec),
            recorded_at=stamp(rec),
            text=text,
            artifact_digest=None,
            media_type="text/plain; charset=utf-8",
            byte_size=len(text.encode()),
            client_capture_id=None,
        )
        self.store.insert(item, also=(lambda c: flag_word_list(c, item_id)) if risk else None)
        return item_id

    def document(self, *, captured: datetime | None = None) -> str:
        item_id = str(uuid.uuid7())
        digest, size = self.store.artifacts.put(
            io.BytesIO(b"%PDF made-up " + item_id.encode()), max_bytes=1 << 20
        )
        rec = NOW - timedelta(days=1)
        self.store.insert(
            Item(
                id=item_id,
                form="document",
                layer="own",
                layer_basis="made up",
                layer_confirmed=False,
                origin="capture",
                actor="owner",
                captured_at=stamp(captured or rec),
                recorded_at=stamp(rec),
                text=None,
                artifact_digest=digest,
                media_type="application/pdf",
                byte_size=size,
                client_capture_id=None,
            )
        )
        return item_id

    def _state(self, item_id: str) -> None:
        self.holdings.execute(
            "INSERT INTO interpret_state (item_id, status, updated_at) VALUES (?, 'done', ?) "
            "ON CONFLICT (item_id) DO UPDATE SET updated_at = excluded.updated_at, "
            "version = version + 1",
            (item_id, stamp(datetime.now(UTC))),
        )

    def reading(self, item_id: str, text: str, *, replace_current: bool = False) -> str:
        rid = str(uuid.uuid7())
        now = stamp(datetime.now(UTC))
        with write_tx(self.holdings):
            if replace_current:
                self.holdings.execute(
                    "UPDATE reading SET superseded_at = ? WHERE item_id = ? "
                    "AND superseded_at IS NULL",
                    (now, item_id),
                )
            self.holdings.execute(
                "INSERT INTO reading (id, item_id, kind, mechanism, text, created_at) "
                "VALUES (?, ?, 'pdf-text', 'code', ?, ?)",
                (rid, item_id, text, now),
            )
            self._state(item_id)
        return rid

    def fact(self, item_id: str, kind: str, value: str, **cols: Any) -> str:
        pid, fid = str(uuid.uuid7()), str(uuid.uuid7())
        now = stamp(datetime.now(UTC))
        with write_tx(self.holdings):
            self.holdings.execute(
                "INSERT INTO proposal (id, item_id, vocabulary, model, created_at, status, body) "
                "VALUES (?, ?, 'derive/1', 'made/up', ?, 'applied', '{}')",
                (pid, item_id, now),
            )
            self.holdings.execute(
                "INSERT INTO fact (id, item_id, proposal_id, type, value, iso_date, amount, "
                "currency, span_start, span_end, confidence, model, derived_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1, 0.9, 'made/up', ?)",
                (
                    fid,
                    item_id,
                    pid,
                    kind,
                    value,
                    cols.get("iso_date"),
                    cols.get("amount"),
                    cols.get("currency"),
                    now,
                ),
            )
            self._state(item_id)
        return fid

    # --- the index -----------------------------------------------------------------------

    def cycle(
        self,
        *,
        embed: bool = False,
        s: InterpretSettings | None = None,
        now: datetime = NOW,
    ) -> IndexReport:
        settings = s or self.settings()
        or_ = self.client(settings) if embed else None
        try:
            return indexer.index_cycle(
                self.holdings, self.index, self.ops, self.audit, or_, settings, now
            )
        finally:
            if or_ is not None:
                or_.close()

    def drain(self, **kw: Any) -> list[IndexReport]:
        out: list[IndexReport] = []
        for _ in range(50):
            r = self.cycle(**kw)
            out.append(r)
            if r.items == 0 and r.vectors == 0 and r.removed == 0:
                return out
        raise AssertionError("the index did not settle")

    def rows(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        return self.index.execute(sql, args).fetchall()


def make_idx(tmp: Path) -> Idx:
    env = make_env(tmp)
    holdings = open_db(tmp / "holdings" / "holdings.db")
    migrate(holdings, Store.HOLDINGS)
    store = ItemStore(holdings, ArtifactStore(tmp / "holdings" / "artifacts"))
    index_path = tmp / "index" / "index.db"
    index = open_db(index_path)
    migrate(index, Store.INDEX)
    vectors.load(index)
    vectors.ensure_table(index)
    return Idx(env=env, holdings=holdings, index=index, store=store, index_path=index_path)


def with_cap(s: InterpretSettings, cap: float | None) -> InterpretSettings:
    return replace(s, cap_usd=cap)
