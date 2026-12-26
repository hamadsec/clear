"""The models each key's account allows (GET /models/user), and each key's state."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from clear.interpret.catalog import allowed, refresh_catalog
from clear.interpret.openrouter import ModelError
from tests.unit.interpret_helpers import CHAT_MODEL, EMBED_MODEL, Env, Recorder, make_env


def _model(mid: str, modalities: list[str], params: list[str], prompt: str = "0.000001") -> Any:
    return {
        "id": mid,
        "pricing": {"prompt": prompt, "completion": "0.000004"},
        "architecture": {"input_modalities": modalities, "output_modalities": ["text"]},
        "supported_parameters": params,
    }


USER_MODELS = [
    _model("google/gemini-4-hydrogen", ["text", "image", "file", "audio"], ["structured_outputs"]),
    _model("made-up/plain-model", ["text"], ["temperature"]),
    _model("made-up/no-price", ["text"], [], prompt="-1"),
]
EMBED_MODELS = [_model(EMBED_MODEL, ["text"], [])]


def answer(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/models/user"):
        return httpx.Response(200, json={"data": USER_MODELS, "total_count": 3, "links": {}})
    if request.url.path.endswith("/embeddings/models"):
        return httpx.Response(200, json={"data": EMBED_MODELS, "total_count": 1, "links": {}})
    return httpx.Response(404)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return make_env(tmp_path, catalog=False)


def test_catalog_marks_a_model_the_account_refuses(env: Env) -> None:
    rec = Recorder(answer)
    refresh_catalog(env.ops, "main", env.client(rec))
    assert allowed(env.ops, "main", CHAT_MODEL) is None  # not in /models/user: refused
    row = allowed(env.ops, "main", "google/gemini-4-hydrogen")
    assert row is not None
    assert json.loads(row["input_modalities"]) == ["text", "image", "file", "audio"]
    assert row["structured_outputs"] == 1 and row["prompt_usd"] == pytest.approx(0.000001)
    plain = allowed(env.ops, "main", "made-up/plain-model")
    assert plain is not None and plain["structured_outputs"] == 0
    assert allowed(env.ops, "main", "made-up/no-price") is None  # no usable price: refused
    assert allowed(env.ops, "second", "google/gemini-4-hydrogen") is None  # per slot
    state = env.ops.execute("SELECT state FROM key_status WHERE key_slot = 'main'").fetchone()
    assert state["state"] == "ok"
    assert [r.url.path for r in rec.requests] == ["/api/v1/models/user"]
    assert rec.requests[0].method == "GET" and rec.requests[0].content == b""


def test_the_embed_slot_also_reads_the_embeddings_models(env: Env) -> None:
    rec = Recorder(answer)
    refresh_catalog(env.ops, "second", env.client(rec))
    assert allowed(env.ops, "second", EMBED_MODEL) is not None
    assert sorted(r.url.path for r in rec.requests) == [
        "/api/v1/embeddings/models",
        "/api/v1/models/user",
    ]


def test_a_refresh_replaces_the_slots_list(env: Env) -> None:
    refresh_catalog(env.ops, "main", env.client(Recorder(answer)))
    USER_MODELS_LATER = [_model("made-up/plain-model", ["text"], [])]

    def later(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": USER_MODELS_LATER})

    refresh_catalog(env.ops, "main", env.client(Recorder(later)))
    assert allowed(env.ops, "main", "google/gemini-4-hydrogen") is None
    assert allowed(env.ops, "main", "made-up/plain-model") is not None


def test_catalog_401_marks_the_key_invalid(env: Env) -> None:
    refresh_catalog(env.ops, "main", env.client(Recorder(answer)))
    rec = Recorder(lambda r: httpx.Response(401, json={"error": {"code": 401}}))
    refresh_catalog(env.ops, "main", env.client(rec))
    state = env.ops.execute("SELECT state FROM key_status WHERE key_slot = 'main'").fetchone()
    assert state["state"] == "invalid"
    assert allowed(env.ops, "main", "google/gemini-4-hydrogen") is not None  # list kept
    assert env.ops.execute("SELECT count(*) FROM model_call").fetchone()[0] == 0  # not metered


@pytest.mark.parametrize(
    ("status", "state"), [(402, "out_of_credit"), (500, "unreachable"), (429, "unreachable")]
)
def test_catalog_other_failures_set_the_key_state(env: Env, status: int, state: str) -> None:
    refresh_catalog(env.ops, "main", env.client(Recorder(lambda r: httpx.Response(status))))
    row = env.ops.execute("SELECT state FROM key_status WHERE key_slot = 'main'").fetchone()
    assert row["state"] == state


def test_catalog_with_no_key_marks_the_slot_absent(tmp_path: Path) -> None:
    env = make_env(tmp_path, key=None, catalog=False)
    rec = Recorder(answer)
    refresh_catalog(env.ops, "main", env.client(rec))
    row = env.ops.execute("SELECT state FROM key_status WHERE key_slot = 'main'").fetchone()
    assert row["state"] == "absent" and rec.requests == []
    with pytest.raises(ModelError) as e:
        env.client(rec).list_models("main")
    assert e.value.kind == "no_key"


# --- 0.3.1: the reasoning control each model takes -------------------------------------------


def _reasoner(mid: str, params: list[str], reasoning: Any = None) -> Any:
    m = _model(mid, ["text"], ["structured_outputs", *params])
    return m | ({"reasoning": reasoning} if reasoning is not None else {})


def test_catalog_records_the_lightest_reasoning_effort_each_model_takes(env: Env) -> None:
    """A reasoning model left at its default ('max' for GLM 5.3 Flash, OpenRouter's model
    list 2026-12-26) used the whole derive budget on a short note (Task 12 step 7)."""
    glm = {"mandatory": True, "supported_efforts": ["max", "high", "low"], "default_effort": "max"}
    models = [
        _reasoner("made-up/glm-like", ["reasoning"], glm),
        _reasoner("made-up/efforts-unknown", ["reasoning"]),
        _reasoner("made-up/heavy-only", ["reasoning"], {"supported_efforts": ["xhigh", "high"]}),
        _reasoner("made-up/minimal", ["reasoning"], {"supported_efforts": ["minimal", "none"]}),
        _reasoner("made-up/odd", ["reasoning"], {"supported_efforts": "low"}),
        _reasoner("made-up/no-reasoning-param", [], glm),
    ]

    def listing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": models})

    refresh_catalog(env.ops, "main", env.client(Recorder(listing)))

    def effort(mid: str) -> Any:
        row = allowed(env.ops, "main", mid)
        assert row is not None
        return row["reasoning_effort"]

    assert effort("made-up/glm-like") == "low"
    assert effort("made-up/efforts-unknown") == "low"
    assert effort("made-up/heavy-only") == "high"
    assert effort("made-up/minimal") == "minimal"  # never "none": a mandatory model refuses it
    assert effort("made-up/odd") == "low"
    assert effort("made-up/no-reasoning-param") is None  # nothing to send, nothing sent
