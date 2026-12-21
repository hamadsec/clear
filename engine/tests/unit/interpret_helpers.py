"""A made-up install for the OpenRouter client tests: ops and audit stores, a key file, a
catalog, and a mock transport that records every request. No test reaches the real OpenRouter."""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from clear.audit import AuditLog
from clear.config import Config
from clear.db import open_db
from clear.interpret.openrouter import OpenRouter
from clear.interpret.settings import InterpretSettings, load_settings
from clear.migrate import migrate
from clear.stores import Store

# Shaped like an OpenRouter key so the redaction is tested, but made up. Built at run time so no
# secret scanner mistakes this file for a leak.
MADE_UP_KEY = "sk-" + "or-v1-" + "0123456789abcdef" * 4
MADE_UP_KEY_2 = "sk-" + "or-v1-" + "fedcba9876543210" * 4
CHAT_MODEL = "z-ai/glm-5.3-flash"
EMBED_MODEL = "baai/bge-m3"
PROMPT_USD = 0.000001  # per token, made up
COMPLETION_USD = 0.000004

Handler = Callable[[httpx.Request], httpx.Response]


def stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass
class Recorder:
    """A mock transport. `handler` answers; every request is kept, with its parsed body."""

    handler: Handler
    requests: list[httpx.Request] = field(default_factory=list)
    bodies: list[dict[str, Any]] = field(default_factory=list)

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            raw = request.read()
            self.bodies.append(json.loads(raw) if raw else {})
            return self.handler(request)

        return httpx.MockTransport(handle)


def chat_reply(
    data: object = None,
    *,
    cost: float | None = 0.0021,
    finish: str = "stop",
    content: str | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {
        "id": "gen-made-up",
        "model": CHAT_MODEL,
        "provider": "MadeUpHost",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish,
                "message": {
                    "role": "assistant",
                    "content": content if content is not None else json.dumps(data or {"ok": 1}),
                },
            }
        ],
        "usage": {"prompt_tokens": 120, "completion_tokens": 30},
    }
    if cost is not None:
        body["usage"]["cost"] = cost
    return httpx.Response(200, json=body)


def ok_chat(request: httpx.Request) -> httpx.Response:
    return chat_reply()


@dataclass
class Env:
    tmp: Path
    cfg: Config
    ops: sqlite3.Connection
    audit_conn: sqlite3.Connection
    secrets: Path

    @property
    def audit(self) -> AuditLog:
        return AuditLog(self.audit_conn, "worker")

    def settings(self, **changes: Any) -> InterpretSettings:
        s = replace(load_settings(self.ops), cap_usd=10.0)
        return replace(s, **changes)

    def client(
        self,
        rec: Recorder,
        settings: InterpretSettings | None = None,
        ops: sqlite3.Connection | None = None,
    ) -> OpenRouter:
        return OpenRouter(
            self.cfg,
            ops or self.ops,
            self.audit,
            settings or self.settings(),
            transport=rec.transport(),
            secrets=self.secrets,
        )

    def second_ops(self) -> sqlite3.Connection:
        return open_db(self.tmp / "ops" / "ops.db")

    def calls(self) -> list[sqlite3.Row]:
        return self.ops.execute("SELECT * FROM model_call ORDER BY at, id").fetchall()

    def seed_spend(self, usd: float, at: datetime | None = None) -> None:
        self.ops.execute(
            "INSERT INTO model_call (id, at, point, key_slot, model, outcome, cost_usd, "
            "cost_basis, seconds) VALUES (?, ?, 'derive', 'main', ?, 'ok', ?, 'reported', 1.0)",
            (f"seed-{usd}-{at}", stamp(at or datetime.now(UTC)), CHAT_MODEL, usd),
        )


def make_env(tmp: Path, *, key: str | None = MADE_UP_KEY, catalog: bool = True) -> Env:
    ops = open_db(tmp / "ops" / "ops.db")
    migrate(ops, Store.OPS)
    audit_conn = open_db(tmp / "audit" / "audit.db")
    migrate(audit_conn, Store.AUDIT)
    secrets = tmp / "secrets"
    secrets.mkdir()
    (secrets / "openrouter_key").write_text(key or "", encoding="ascii")
    (secrets / "openrouter_key_2").write_text(MADE_UP_KEY_2, encoding="ascii")
    cfg = replace(Config(), data_root=tmp, timezone="UTC")
    if catalog:
        now = stamp(datetime.now(UTC))
        ops.executemany(
            "INSERT INTO model_catalog (key_slot, model, prompt_usd, completion_usd, "
            "input_modalities, structured_outputs, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("main", CHAT_MODEL, PROMPT_USD, COMPLETION_USD, '["text"]', 1, now),
                ("second", EMBED_MODEL, PROMPT_USD, 0.0, '["text"]', 0, now),
            ],
        )
    return Env(tmp=tmp, cfg=cfg, ops=ops, audit_conn=audit_conn, secrets=secrets)


MESSAGES = [{"role": "user", "content": "made-up note about a blue umbrella"}]
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"ok": {"type": "integer"}},
    "required": ["ok"],
    "additionalProperties": False,
}
