"""The one OpenRouter client: checks before sending, the policy on every request, the outcome
of every call in ops.db `model_call`, and no key or content where it does not belong."""

import ast
import json
import logging
import math
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from clear.interpret import openrouter
from clear.interpret.openrouter import ModelError, redact
from tests.unit.interpret_helpers import (
    CHAT_MODEL,
    MADE_UP_KEY,
    MESSAGES,
    SCHEMA,
    Env,
    Recorder,
    chat_reply,
    make_env,
    ok_chat,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "clear"


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return make_env(tmp_path)


def derive(client: Any, **kw: Any) -> Any:
    args: dict[str, Any] = {
        "item_id": "0193f0aa-0000-7000-8000-000000000001",
        "digest": "a" * 64,
        "messages": MESSAGES,
        "schema": SCHEMA,
        "estimate_usd": 0.02,
        "max_tokens": 500,
    } | kw
    return client.call("derive", **args)


def test_fr_19_7_every_call_records_model_cost_and_time(env: Env) -> None:
    rec = Recorder(ok_chat)
    reply = derive(env.client(rec))
    assert reply.data == {"ok": 1}
    assert reply.cost_usd == pytest.approx(0.0021)
    assert reply.model == CHAT_MODEL and reply.provider == "MadeUpHost"
    (row,) = env.calls()
    assert row["point"] == "derive" and row["key_slot"] == "main"
    assert row["model"] == CHAT_MODEL and row["provider"] == "MadeUpHost"
    assert row["item_id"] == "0193f0aa-0000-7000-8000-000000000001"
    assert row["outcome"] == "ok" and row["error_class"] is None
    assert row["cost_usd"] == pytest.approx(0.0021) and row["cost_basis"] == "reported"
    assert row["seconds"] >= 0 and row["prompt_tokens"] == 120 and row["completion_tokens"] == 30
    assert row["at"].endswith("Z")


def test_nfr_9_1_cap_blocks_before_sending(env: Env) -> None:
    env.seed_spend(9.99)
    rec = Recorder(ok_chat)
    with pytest.raises(ModelError) as e:
        derive(env.client(rec, env.settings(cap_usd=10.0)), estimate_usd=0.02)
    assert e.value.kind == "cap_reached" and rec.requests == []
    assert len(env.calls()) == 1  # only the seed: no row while paused (pre-flight F15)


def test_nfr_9_1_no_cap_set_blocks_before_sending(env: Env) -> None:
    rec = Recorder(ok_chat)
    with pytest.raises(ModelError) as e:
        derive(env.client(rec, env.settings(cap_usd=None)))
    assert e.value.kind == "cap_reached" and rec.requests == [] and env.calls() == []


def test_no_key_and_an_invalid_key_send_nothing_and_write_no_row(tmp_path: Path) -> None:
    env = make_env(tmp_path, key=None)
    rec = Recorder(ok_chat)
    with pytest.raises(ModelError) as e:
        derive(env.client(rec))
    assert e.value.kind == "no_key"
    (env.secrets / "openrouter_key").write_text(MADE_UP_KEY, encoding="ascii")
    env.ops.execute(
        "INSERT INTO key_status VALUES ('main', 'invalid', '2026-12-01T00:00:00.000000Z')"
    )
    with pytest.raises(ModelError) as e:
        derive(env.client(rec))
    assert e.value.kind == "key_invalid"
    assert rec.requests == [] and env.calls() == []


def test_a_point_switched_off_sends_nothing_and_is_recorded_not_sent(env: Env) -> None:
    s = env.settings()
    points = dict(s.points)
    points["derive"] = replace(points["derive"], enabled=False)
    rec = Recorder(ok_chat)
    with pytest.raises(ModelError) as e:
        derive(env.client(rec, replace(s, points=points)))
    assert e.value.kind == "disabled" and rec.requests == []
    (row,) = env.calls()
    assert (row["outcome"], row["cost_usd"], row["cost_basis"]) == ("not_sent", 0.0, "none")


def test_a_model_not_in_the_catalog_is_refused_without_sending(env: Env) -> None:
    env.ops.execute("DELETE FROM model_catalog WHERE model = ?", (CHAT_MODEL,))
    rec = Recorder(ok_chat)
    with pytest.raises(ModelError) as e:
        derive(env.client(rec))
    assert e.value.kind == "refused" and rec.requests == []
    (row,) = env.calls()
    assert (row["outcome"], row["cost_usd"], row["cost_basis"]) == ("refused", 0.0, "none")


def _status(code: int, headers: dict[str, str] | None = None) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            code, headers=headers, json={"error": {"code": code, "message": "made-up error"}}
        )

    return handler


def _raise(exc: type[Exception]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc("made-up network trouble")

    return handler


ERROR_CASES: list[tuple[str, Any, str]] = [
    ("401", _status(401), "key_invalid"),
    ("402", _status(402), "out_of_credit"),
    ("429", _status(429, {"Retry-After": "7"}), "rate_limited"),
    ("403 guardrail", _status(403), "refused"),
    ("404", _status(404), "refused"),
    ("400", _status(400), "bad_request"),
    ("413", _status(413), "bad_request"),
    ("408", _status(408), "unavailable"),
    ("500", _status(500), "unavailable"),
    ("502", _status(502), "unavailable"),
    ("503", _status(503), "unavailable"),
    ("timeout", _raise(httpx.ReadTimeout), "unavailable"),
    ("connection", _raise(httpx.ConnectError), "unavailable"),
    ("cut_short", lambda r: chat_reply(finish="length"), "cut_short"),
    ("no choices", lambda r: httpx.Response(200, json={"error": {"code": 502}}), "cut_short"),
    ("empty content", lambda r: chat_reply(content=""), "cut_short"),
    ("not_json", lambda r: chat_reply(content="this is not json"), "not_json"),
    ("json not an object", lambda r: chat_reply(content="[1, 2]"), "not_json"),
]


@pytest.mark.parametrize(("case", "handler", "kind"), ERROR_CASES, ids=[c[0] for c in ERROR_CASES])
def test_review_focus_1_each_error_maps_to_its_kind(
    env: Env, case: str, handler: Any, kind: str
) -> None:
    rec = Recorder(handler)
    with pytest.raises(ModelError) as e:
        derive(env.client(rec))
    assert e.value.kind == kind
    assert e.value.retry_after_s == (7.0 if case == "429" else None)
    (row,) = env.calls()
    assert row["error_class"] == kind
    expected = "refused" if kind == "refused" else "failed"
    assert row["outcome"] == ("not_sent" if case == "connection" else expected)
    state = env.ops.execute("SELECT state FROM key_status WHERE key_slot = 'main'").fetchone()
    if case == "401":
        assert state["state"] == "invalid"
    if case == "402":
        assert state["state"] == "out_of_credit"


def test_refused_status_costs_nothing(env: Env) -> None:
    for code in (401, 402, 403, 404, 429, 500, 503):
        with pytest.raises(ModelError):
            derive(env.client(Recorder(_status(code))))
        env.ops.execute("DELETE FROM key_status")
    rows = env.calls()
    assert len(rows) == 7
    assert all(r["cost_usd"] == 0 and r["cost_basis"] == "none" for r in rows)


def test_a_connection_that_never_opened_costs_nothing(env: Env) -> None:
    with pytest.raises(ModelError):
        derive(env.client(Recorder(_raise(httpx.ConnectError))))
    (row,) = env.calls()
    assert (row["outcome"], row["cost_usd"], row["cost_basis"]) == ("not_sent", 0.0, "none")


def test_a_timeout_after_sending_counts_at_the_estimate(env: Env) -> None:
    with pytest.raises(ModelError):
        derive(env.client(Recorder(_raise(httpx.ReadTimeout))), estimate_usd=0.03)
    (row,) = env.calls()
    assert (row["outcome"], row["cost_basis"]) == ("failed", "estimated")
    assert row["cost_usd"] == pytest.approx(0.03)


def test_fr_19_3_key_never_in_rows_logs_or_errors(
    env: Env, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    def echo(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {MADE_UP_KEY}"
        message = f"bad key {MADE_UP_KEY}; you sent {request.headers['authorization']}"
        return httpx.Response(400, json={"error": {"code": 400, "message": message}})

    with pytest.raises(ModelError) as e:
        derive(env.client(Recorder(echo)))
    out = capsys.readouterr()
    seen = [str(e.value), repr(e.value), out.out, out.err, caplog.text]
    for table in ("model_call", "key_status", "model_catalog", "setting"):
        seen += [json.dumps([list(r) for r in env.ops.execute(f"SELECT * FROM {table}")])]  # noqa: S608
    seen += [json.dumps([list(r) for r in env.audit_conn.execute("SELECT * FROM audit")])]
    for text in seen:
        assert MADE_UP_KEY not in text
        assert MADE_UP_KEY[:20] not in text


def test_redact_removes_anything_shaped_like_a_key() -> None:
    text = f"key {MADE_UP_KEY} header Bearer abc.def-123 end"
    out = redact(text)
    assert MADE_UP_KEY not in out and "abc.def-123" not in out
    assert out.startswith("key ") and out.endswith(" end")


def test_policy_is_sent_with_every_request(env: Env) -> None:
    rec = Recorder(ok_chat)
    derive(env.client(rec))
    body = rec.bodies[0]
    assert body["provider"] == {
        "zdr": True,
        "data_collection": "deny",
        "ignore": list(env.settings().policy.ignore),
        "require_parameters": True,
    }
    assert body["model"] == CHAT_MODEL and body["temperature"] == 0 and body["max_tokens"] == 500
    assert body["messages"] == MESSAGES
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "derive", "strict": True, "schema": SCHEMA},
    }
    assert "plugins" not in body
    assert str(rec.requests[0].url) == "https://openrouter.ai/api/v1/chat/completions"

    def embedding(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0] * 768}]})

    erec = Recorder(embedding)
    env.client(erec).embed(texts=["made-up"], estimate_usd=0.001)
    assert erec.bodies[0]["provider"] == body["provider"]
    assert str(erec.requests[0].url) == "https://openrouter.ai/api/v1/embeddings"
    assert erec.requests[0].headers["authorization"].endswith("fedcba9876543210")  # slot second


def test_no_schema_and_no_plugins_send_neither_field(env: Env) -> None:
    rec = Recorder(ok_chat)
    derive(env.client(rec), schema=None)
    assert "response_format" not in rec.bodies[0] and "plugins" not in rec.bodies[0]


def test_audit_line_before_send_holds_no_content(env: Env) -> None:
    seen_at_send: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_at_send.append(env.audit_conn.execute("SELECT count(*) FROM audit").fetchone()[0])
        return chat_reply()

    derive(env.client(Recorder(handler)))
    assert seen_at_send == [1]
    (line,) = env.audit_conn.execute("SELECT * FROM audit").fetchall()
    assert (line["op"], line["purpose"], line["actor"]) == (
        "interpret.send",
        "interpret:derive",
        "worker",
    )
    assert line["item_id"] == "0193f0aa-0000-7000-8000-000000000001"
    assert line["digest"] == "a" * 64
    env.audit_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    env.ops.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for path in (env.tmp / "audit" / "audit.db", env.tmp / "ops" / "ops.db"):
        raw = path.read_bytes()
        assert b"blue umbrella" not in raw


def test_nothing_is_audited_when_nothing_is_sent(env: Env) -> None:
    with pytest.raises(ModelError):
        derive(env.client(Recorder(ok_chat), env.settings(cap_usd=None)))
    assert env.audit_conn.execute("SELECT count(*) FROM audit").fetchone()[0] == 0


def test_base_url_from_config_is_used(env: Env) -> None:
    env.cfg = replace(env.cfg, interpret_base_url="http://openrouter-stub:8080/api/v1")
    rec = Recorder(ok_chat)
    derive(env.client(rec))
    assert str(rec.requests[0].url) == "http://openrouter-stub:8080/api/v1/chat/completions"


def test_only_openrouter_module_imports_httpx() -> None:
    importers = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            if any(n == "httpx" or n.startswith("httpx.") for n in names):
                importers.append(path.relative_to(SRC).as_posix())
    # The AI provider's client, and the push sender (Phase 5 Task 5), which only ever sends to
    # the push services' own hosts (remind/push.py endpoint_allowed).
    assert sorted(importers) == ["interpret/openrouter.py", "remind/push.py"]


def test_embed_vectors_are_unit_length(env: Env) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "baai/bge-m3",
                "data": [
                    {"index": 1, "embedding": [3.0, 4.0] + [0.0] * 766},
                    {"index": 0, "embedding": [float(i % 7) for i in range(768)]},
                ],
                "usage": {"prompt_tokens": 10, "total_tokens": 10, "cost": 0.00001},
            },
        )

    rec = Recorder(handler)
    vectors, cost = env.client(rec).embed(texts=["made-up one", "made-up two"], estimate_usd=0.001)
    assert rec.bodies[0]["dimensions"] == 768 and rec.bodies[0]["model"] == "baai/bge-m3"
    assert rec.bodies[0]["input"] == ["made-up one", "made-up two"]
    assert len(vectors) == 2 and all(len(v) == 768 for v in vectors)
    assert all(math.isclose(math.sqrt(sum(x * x for x in v)), 1.0) for v in vectors)
    assert vectors[1][:2] == pytest.approx([0.6, 0.8])  # sorted by index
    assert cost == pytest.approx(0.00001)
    (row,) = env.calls()
    assert (row["point"], row["key_slot"], row["cost_basis"]) == ("embed", "second", "reported")


@pytest.mark.parametrize(
    "data",
    [
        [{"index": 0, "embedding": [0.0] * 768}],  # no direction
        [],  # one vector short
    ],
)
def test_embed_reply_of_the_wrong_shape_is_not_json(env: Env, data: list[Any]) -> None:
    rec = Recorder(lambda r: httpx.Response(200, json={"data": data}))
    with pytest.raises(ModelError) as e:
        env.client(rec).embed(texts=["made-up"], estimate_usd=0.001)
    assert e.value.kind == "not_json"
    (row,) = env.calls()
    assert row["cost_basis"] == "estimated"


def test_embed_vectors_of_the_wrong_size_are_refused_not_truncated(env: Env) -> None:
    """Phase 4 Task 2: `dimensions` not honoured is a bad request, with Clear's own reason."""
    data = [{"index": 0, "embedding": [1.0] * 1024}]
    rec = Recorder(lambda r: httpx.Response(200, json={"data": data}))
    with pytest.raises(ModelError) as e:
        env.client(rec).embed(texts=["made-up"], estimate_usd=0.001, item_id="made-up-id")
    assert e.value.kind == "bad_request"
    assert str(e.value) == "the embedding model returned vectors of the wrong size"
    (row,) = env.calls()
    assert (row["error_class"], row["item_id"]) == ("bad_request", "made-up-id")


PLUGINS = [{"id": "file-parser", "pdf": {"engine": "native"}}]


def test_no_plugin_runs_under_zero_data_retention(env: Env) -> None:
    """ZDR "does not apply to plugins and tools you choose to enable" (OpenRouter ZDR docs)."""
    rec = Recorder(ok_chat)
    with pytest.raises(ModelError) as e:
        derive(env.client(rec), plugins=PLUGINS)
    assert e.value.kind == "bad_request" and rec.requests == []
    assert env.calls() == []
    assert env.audit_conn.execute("SELECT count(*) FROM audit").fetchone()[0] == 0


def test_plugins_are_sent_only_when_zero_retention_is_off(env: Env) -> None:
    s = env.settings()
    rec = Recorder(ok_chat)
    derive(env.client(rec, replace(s, policy=replace(s.policy, zdr=False))), plugins=PLUGINS)
    assert rec.bodies[0]["plugins"] == PLUGINS
    assert "zdr" not in rec.bodies[0]["provider"]


def _drip(request: httpx.Request) -> httpx.Response:
    def forever() -> Any:
        while True:
            yield b" "

    return httpx.Response(200, content=forever())


@pytest.fixture
def fast_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each look at the clock moves it on 10 s, so a reply that drips forever passes the
    deadline after a few bytes without the test waiting."""
    now = [0.0]

    def tick() -> float:
        now[0] += 10.0
        return now[0]

    monkeypatch.setattr(openrouter, "_clock", tick)


def test_a_reply_that_drips_forever_stops_at_the_deadline(env: Env, fast_clock: None) -> None:
    with pytest.raises(ModelError) as e:
        derive(env.client(Recorder(_drip)), estimate_usd=0.03)
    assert e.value.kind == "unavailable"
    (row,) = env.calls()
    assert (row["outcome"], row["cost_basis"]) == ("failed", "estimated")
    assert row["cost_usd"] == pytest.approx(0.03)  # sent: it may have been billed (F14)


def test_a_model_list_that_drips_forever_stops_at_the_deadline(env: Env, fast_clock: None) -> None:
    with pytest.raises(ModelError) as e:
        env.client(Recorder(_drip)).list_models("main")
    assert e.value.kind == "unavailable"


def _huge(sized: bool, size: int) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if sized:
            return httpx.Response(200, content=b" " * size)

        def chunks() -> Any:
            for _ in range(size // 65536 + 1):
                yield b" " * 65536

        return httpx.Response(200, content=chunks())

    return handler


@pytest.mark.parametrize("sized", [True, False], ids=["content-length", "chunked"])
def test_an_oversized_reply_is_refused_while_reading(env: Env, sized: bool) -> None:
    with pytest.raises(ModelError) as e:
        derive(env.client(Recorder(_huge(sized, openrouter.CHAT_REPLY_MAX_BYTES + 1))))
    assert e.value.kind == "not_json"
    (row,) = env.calls()
    assert (row["outcome"], row["cost_basis"]) == ("failed", "estimated")
    with pytest.raises(ModelError) as e:
        env.client(Recorder(_huge(sized, openrouter.LIST_REPLY_MAX_BYTES + 1))).list_models("main")
    assert e.value.kind == "not_json"


def test_a_compressed_reply_is_not_decompressed(env: Env) -> None:
    rec = Recorder(
        lambda r: httpx.Response(
            200, content=iter([b"\x1f\x8b made-up"]), headers={"Content-Encoding": "gzip"}
        )
    )
    with pytest.raises(ModelError) as e:
        derive(env.client(rec))
    assert e.value.kind == "not_json"
    assert rec.requests[0].headers["accept-encoding"] == "identity"


@pytest.mark.parametrize("where", ["body", "content"])
def test_a_deeply_nested_reply_is_not_json(env: Env, where: str) -> None:
    deep = "[" * 200_000 + "]" * 200_000
    if where == "body":
        handler: Any = lambda r: httpx.Response(200, content=deep.encode())  # noqa: E731
    else:
        handler = lambda r: chat_reply(content=deep)  # noqa: E731
    with pytest.raises(ModelError) as e:
        derive(env.client(Recorder(handler)))
    assert e.value.kind == "not_json"


# --- 0.3.1: the reasoning control ------------------------------------------------------------


def test_the_reasoning_control_is_sent_when_the_model_takes_one(env: Env) -> None:
    rec = Recorder(ok_chat)
    derive(env.client(rec))
    assert "reasoning" not in rec.bodies[0]  # the catalog names no control: none is sent
    env.ops.execute(
        "UPDATE model_catalog SET reasoning_effort = 'low' WHERE model = ?", (CHAT_MODEL,)
    )
    derive(env.client(rec))
    body = rec.bodies[1]
    # Light reasoning, and its text left out of the reply (OpenRouter reasoning docs,
    # 2026-12-26). require_parameters stays: a provider that cannot take it is not chosen.
    assert body["reasoning"] == {"effort": "low", "exclude": True}
    assert body["provider"]["require_parameters"] is True
