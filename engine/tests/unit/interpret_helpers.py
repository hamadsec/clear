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


# --- a made-up OpenRouter for the worker and the routes (Tasks 7 and 9) ---------------------

SCAN_MODEL = "google/gemini-4-hydrogen"
NOTE = (
    "Meeting with Aino Virtanen in Tampere on 3.1.2027. Lasku 1 234,50 € maksetaan. "
    "I will call the plumber."
)
READ_TEXT = "Kuitti: Tampere 3.1.2027, yhteensä 1 234,50 €"
SPOKEN = "Remember to call the plumber in Tampere"
# Facts the fake model proposes for any of these quotes it finds in what it was sent.
KNOWN: list[dict[str, Any]] = [
    {"type": "person", "quote": "Aino Virtanen"},
    {"type": "place", "quote": "Tampere"},
    {"type": "date", "quote": "3.1.2027", "iso_date": "2027-01-03"},
    {"type": "amount", "quote": "1 234,50 €", "amount": "1234.50", "currency": "EUR"},
    {"type": "commitment", "quote": "call the plumber"},
]


def wire_fact(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "op": "add_fact",
        "type": "commitment",
        "value": kw.get("quote"),
        "quote": None,
        "occurrence": None,
        "iso_date": None,
        "amount": None,
        "currency": None,
        "confidence": 0.9,
        "language": "fi",
    }
    return base | kw


def wire_flag(op: str, quote: str) -> dict[str, Any]:
    return {k: None for k in wire_fact()} | {"op": op, "quote": quote}


def wire_action(**kw: Any) -> dict[str, Any]:
    """A `propose_action` as a model sends it on the wire (derive/2): every wire field, the
    fact-only ones null."""
    base: dict[str, Any] = {
        "op": "propose_action",
        "type": None,
        "value": None,
        "quote": None,
        "occurrence": None,
        "iso_date": None,
        "amount": None,
        "currency": None,
        "action": "do the made-up thing",
        "trigger": None,
        "trigger_on": None,
        "due_on": None,
        "ends_on": None,
        "consequence": None,
        "owed_by": "me",
        "other_party": None,
        "set_by_other": False,
        "gated": False,
        "options": None,
        "confidence": 0.9,
        "language": "en",
    }
    return base | kw


def proposal2(*ops: dict[str, Any], language: str = "fi") -> dict[str, Any]:
    return {"vocabulary": "derive/2", "language": language, "operations": list(ops)}


def proposal(*ops: dict[str, Any]) -> dict[str, Any]:
    return {"vocabulary": "derive/1", "language": "fi", "operations": list(ops)}


def user_text(body: dict[str, Any]) -> str:
    content = body["messages"][-1]["content"]
    return content if isinstance(content, str) else ""


def derive_for(text: str, known: list[dict[str, Any]] = KNOWN) -> dict[str, Any]:
    return proposal(*(wire_fact(**k) for k in known if k["quote"] in text))


def catalog_model(mid: str, modalities: list[str]) -> dict[str, Any]:
    return {
        "id": mid,
        "pricing": {"prompt": str(PROMPT_USD), "completion": str(COMPLETION_USD)},
        "architecture": {"input_modalities": modalities},
        "supported_parameters": ["structured_outputs"],
    }


Reply = Callable[[dict[str, Any]], httpx.Response]


@dataclass
class Fake:
    """A made-up OpenRouter: answers by point; `on[point]` overrides one point's answer."""

    on: dict[str, Reply] = field(default_factory=dict)
    before: Callable[[httpx.Request], None] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.before is not None:
            self.before(request)
        if request.method == "GET":
            if request.url.path.endswith("/embeddings/models"):
                return httpx.Response(200, json={"data": [catalog_model(EMBED_MODEL, ["text"])]})
            return httpx.Response(
                200,
                json={
                    "data": [
                        catalog_model(CHAT_MODEL, ["text", "image"]),
                        catalog_model(SCAN_MODEL, ["text", "image", "file", "audio"]),
                    ]
                },
            )
        body = json.loads(request.content)
        if request.url.path.endswith("/embeddings"):
            # One made-up unit vector per text (Phase 4): the index tests' own are in
            # tests/unit/search_helpers.py.
            vector = [1.0] + [0.0] * 767
            data = [{"index": i, "embedding": vector} for i in range(len(body["input"]))]
            return httpx.Response(200, json={"data": data, "usage": {"prompt_tokens": 1}})
        point = body["response_format"]["json_schema"]["name"]
        if point in self.on:
            return self.on[point](body)
        if point == "derive":
            return chat_reply(derive_for(user_text(body)))
        if point == "read":
            return chat_reply({"text": READ_TEXT, "language": "fi", "confidence": 0.8})
        return chat_reply({"text": SPOKEN, "language": "en", "confidence": 0.9})


def status_reply(status: int, headers: dict[str, str] | None = None) -> Reply:
    return lambda body: httpx.Response(status, headers=headers or {}, json={"error": {}})


def seed_catalog(ops: sqlite3.Connection) -> None:
    now = stamp(datetime.now(UTC))
    ops.executemany(
        "INSERT OR REPLACE INTO model_catalog (key_slot, model, prompt_usd, completion_usd, "
        "input_modalities, structured_outputs, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("main", CHAT_MODEL, PROMPT_USD, COMPLETION_USD, '["text","image"]', 1, now),
            (
                "main",
                SCAN_MODEL,
                PROMPT_USD,
                COMPLETION_USD,
                '["text","image","file","audio"]',
                1,
                now,
            ),
            ("second", EMBED_MODEL, PROMPT_USD, 0.0, '["text"]', 0, now),
        ],
    )
