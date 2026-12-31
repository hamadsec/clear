"""The worker side of Ask for the acceptance tests (Phase 4 Task 3): the real askline server on
127.0.0.1, the real index built by the real indexer, and a made-up OpenRouter behind both. The
api under test reaches the server over HTTP exactly as it reaches the worker in the stack. No
test reaches the real OpenRouter; every text is made up (FR-21.10)."""

import io
import json
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.config import Config
from clear.db import open_db, write_tx
from clear.help.route import flag_word_list
from clear.interpret.openrouter import OpenRouter
from clear.interpret.settings import load_settings
from clear.items import Item, ItemStore
from clear.layers import Actor
from clear.migrate import migrate
from clear.search import indexer, server, vectors
from clear.stores import Store, artifact_root, db_path
from tests.unit.interpret_helpers import chat_reply, stamp, user_text
from tests.unit.search_helpers import hashed_vector

EXCERPT = re.compile(r'<excerpt n="(\d+)">\n(.*?)\n</excerpt>', re.DOTALL)
QUESTION = re.compile(r"<question>\n(.*?)\n</question>", re.DOTALL)
OWNER = Actor("owner", "owner")


def excerpts_of(body: dict[str, Any]) -> list[str]:
    return [t for _, t in EXCERPT.findall(user_text(body))]


@dataclass
class WorkerStub:
    """`choose(excerpts)` and `summary(excerpts)` answer the chat calls; `vectors` maps a text
    to the vector the made-up embedding model gives it (others are hashed); `during` runs inside
    each chat call, while the worker is busy with a question."""

    cfg: Config
    secrets: Path
    choose: Callable[[list[str]], Any] = lambda ex: [0]
    summary: Callable[[list[str]], Any] = lambda ex: {"text": "Made-up summary.", "cited": [0]}
    vectors: dict[str, list[float]] = field(default_factory=dict)
    chats: list[dict[str, Any]] = field(default_factory=list)
    embedded: list[str] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)
    delay: float = 0.0
    during: Callable[[], None] | None = None
    srv: server.AskServer | None = None
    url: str = ""

    # --- the made-up OpenRouter ----------------------------------------------------------------

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        if request.url.path.endswith("/embeddings"):
            texts = body["input"]
            self.embedded.extend(texts)
            data = [
                {"index": i, "embedding": self.vectors.get(t) or hashed_vector(t)}
                for i, t in enumerate(texts)
            ]
            return httpx.Response(200, json={"data": data, "usage": {"prompt_tokens": 3}})
        self.chats.append(body)
        if self.during is not None:
            self.during()
        if self.delay:
            time.sleep(self.delay)
        texts = excerpts_of(body)
        props = body["response_format"]["json_schema"]["schema"]["properties"]
        if "cited" in props:
            return chat_reply(self.summary(texts))
        return chat_reply({"chosen": self.choose(texts)})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    @property
    def sent(self) -> list[str]:
        """Every excerpt sent to a chat model."""
        return [t for b in self.chats for t in excerpts_of(b)]

    # --- the server ----------------------------------------------------------------------------

    def start(self) -> str:
        cfg = self.cfg
        self.srv = server.make_server(
            cfg,
            token_reader=lambda: server.read_token(cfg),
            host="127.0.0.1",
            port=0,
            transport=self.transport(),
            secrets=self.secrets,
        )
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        return self.url

    def stop(self) -> None:
        if self.srv is not None:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None

    # --- made-up holdings ----------------------------------------------------------------------

    def _store(self) -> ItemStore:
        conn = open_db(db_path(self.cfg, Store.HOLDINGS))
        return ItemStore(conn, ArtifactStore(artifact_root(self.cfg, Store.HOLDINGS)))

    def note(
        self,
        text: str,
        *,
        layer: str = "own",
        captured: datetime | None = None,
        risk: bool = False,
    ) -> str:
        item_id = str(uuid.uuid7())
        now = datetime.now(UTC)
        store = self._store()
        try:
            store.insert(
                Item(
                    id=item_id,
                    form="text",
                    layer=layer,  # type: ignore[arg-type]
                    layer_basis="made up",
                    layer_confirmed=False,
                    origin="capture",
                    actor="owner",
                    captured_at=stamp(captured or now),
                    recorded_at=stamp(now),
                    text=text,
                    artifact_digest=None,
                    media_type="text/plain; charset=utf-8",
                    byte_size=len(text.encode()),
                    client_capture_id=None,
                ),
                also=(lambda c: flag_word_list(c, item_id)) if risk else None,
            )
        finally:
            store.conn.close()
        return item_id

    def document(self, reading: str) -> str:
        """A made-up PDF whose current reading is `reading`."""
        item_id = str(uuid.uuid7())
        store = self._store()
        try:
            digest, size = store.artifacts.put(
                io.BytesIO(b"%PDF made-up " + item_id.encode()), max_bytes=1 << 20
            )
            now = stamp(datetime.now(UTC))
            store.insert(
                Item(
                    id=item_id,
                    form="document",
                    layer="own",
                    layer_basis="made up",
                    layer_confirmed=False,
                    origin="capture",
                    actor="owner",
                    captured_at=now,
                    recorded_at=now,
                    text=None,
                    artifact_digest=digest,
                    media_type="application/pdf",
                    byte_size=size,
                    client_capture_id=None,
                )
            )
        finally:
            store.conn.close()
        self.reread(item_id, reading)
        return item_id

    def reread(self, item_id: str, text: str) -> str:
        """A new current reading for the item, superseding the old one (a re-read)."""
        rid, now = str(uuid.uuid7()), stamp(datetime.now(UTC))
        conn = open_db(db_path(self.cfg, Store.HOLDINGS))
        try:
            with write_tx(conn):
                conn.execute(
                    "UPDATE reading SET superseded_at = ? WHERE item_id = ? "
                    "AND superseded_at IS NULL",
                    (now, item_id),
                )
                conn.execute(
                    "INSERT INTO reading (id, item_id, kind, mechanism, text, created_at) "
                    "VALUES (?, ?, 'pdf-text', 'code', ?, ?)",
                    (rid, item_id, text, now),
                )
        finally:
            conn.close()
        return rid

    def retract(self, item_id: str) -> None:
        store = self._store()
        try:
            assert store.retract(item_id, OWNER)
        finally:
            store.conn.close()

    # --- the index -----------------------------------------------------------------------------

    def index(self) -> None:
        """The worker's index pass until nothing is left, meaning entries included."""
        cfg = self.cfg
        holdings = open_db(db_path(cfg, Store.HOLDINGS))
        index = open_db(db_path(cfg, Store.INDEX))
        ops = open_db(db_path(cfg, Store.OPS))
        audit = open_db(db_path(cfg, Store.AUDIT))
        try:
            migrate(index, Store.INDEX)
            vectors.load(index)
            vectors.ensure_table(index)
            s = load_settings(ops)
            or_ = OpenRouter(
                cfg,
                ops,
                AuditLog(audit, "worker"),
                s,
                transport=self.transport(),
                secrets=self.secrets,
            )
            try:
                for _ in range(100):
                    r = indexer.index_cycle(
                        holdings, index, ops, AuditLog(audit, "worker"), or_, s, datetime.now(UTC)
                    )
                    if r.items == 0 and r.vectors == 0 and r.removed == 0:
                        return
                raise AssertionError("the index did not settle")
            finally:
                or_.close()
        finally:
            for c in (holdings, index, ops, audit):
                c.close()

    def records(self) -> list[dict[str, Any]]:
        ops = open_db(db_path(self.cfg, Store.OPS), readonly=True)
        try:
            return [dict(r) for r in ops.execute("SELECT * FROM ask_record ORDER BY at, id")]
        finally:
            ops.close()
