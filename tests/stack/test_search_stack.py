"""Search and Ask in the running stack, against the made-up OpenRouter (Phase 4 Task 3).

The api reaches the worker over `askline`, the worker reaches the stub over its internal egress
(tests/stack/compose.stub.yaml). Every byte captured here is made up (FR-21.10).
"""

import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from tests.stack.conftest import require_memory
from tests.stack.test_interpret_stack import StubStack, _everything_sent, stub_stack

DEADLINE_S = 240


@pytest.fixture(scope="module")
def stack_with_stub(built: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[StubStack]:
    require_memory()
    with stub_stack(tmp_path_factory.mktemp("search-stack")) as stub:
        yield stub


def _wait(stub: StubStack, until: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + DEADLINE_S
    while time.monotonic() < deadline:
        if until():
            return
        time.sleep(1)
    raise AssertionError(f"{what} did not happen: " + stub.stack.logs("worker"))


def _capture(c: httpx.Client, text: str, *, locked: bool = False) -> str:
    r = c.post("/v1/captures", data={"text": text, "locked": "true" if locked else "false"})
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


def _search(c: httpx.Client, q: str) -> dict[str, Any]:
    r = c.get("/v1/search", params={"q": q, "limit": 50})
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def _caught_up(c: httpx.Client) -> bool:
    return bool(c.get("/v1/status").json()["search"] == "words and meaning")


def test_fr_19_5_locked_content_never_reaches_worker_or_provider(
    stack_with_stub: StubStack,
) -> None:
    c = stack_with_stub.stack.client()
    stack_with_stub.scenario(mode="normal", choose=[])
    marker = "zqlockmark7731"
    locked = _capture(c, f"Made-up locked note: {marker} harbour lantern 9912.", locked=True)
    opened = _capture(c, "Made-up open note: the harbour lantern is lit at dusk.")
    _wait(stack_with_stub, lambda: _caught_up(c), "the index catching up")
    found = _search(c, f"{marker} harbour lantern")
    assert [m["item"]["id"] for m in found["locked_matches"]] == [locked]  # the owner finds it
    assert marker in found["locked_matches"][0]["excerpt"]
    assert [m["item"]["id"] for m in _search(c, "harbour lantern")["matches"]] == [opened]
    asked = c.post("/v1/ask", json={"question": f"harbour lantern {marker}"})
    assert asked.status_code == 200, asked.text
    assert asked.json()["outcome"] in ("nothing", "answered")
    sent = _everything_sent(stack_with_stub.requests())
    assert "harbour lantern is lit" in sent  # not vacuous: the open note did reach the stub
    assert "9912" not in sent and locked not in sent
    # The question's words reach the provider (they are the question), but the locked note's
    # text never does: its own number and its id are nowhere.
    worker_logs = stack_with_stub.stack.logs("worker")
    assert locked not in worker_logs and "9912" not in worker_logs


def test_ask_end_to_end_quotes_and_links(stack_with_stub: StubStack) -> None:
    c = stack_with_stub.stack.client()
    item = _capture(c, "Made-up: the bicycle pump hangs on the shed door.")
    _wait(stack_with_stub, lambda: _caught_up(c), "the index catching up")
    stack_with_stub.scenario(mode="normal", choose=[0], summary="The pump hangs on the shed door.")
    try:
        asked = c.post("/v1/ask", json={"question": "where does the bicycle pump hang"})
        assert asked.status_code == 200, asked.text
        body = asked.json()
        assert body["outcome"] == "answered", body
        (quote,) = body["quotes"]
        assert quote["item"]["id"] == item
        text = c.get(f"/v1/items/{item}").json()["text"]
        assert quote["text"] == text[quote["start"] : quote["end"]]
        summary = c.post(
            "/v1/ask/summary",
            json={"question": "where does the pump hang", "passage_ids": [quote["passage_id"]]},
        )
        assert summary.json() == {
            "text": "The pump hangs on the shed door.",
            "withheld_reason": None,
            "written_by": "AI",
        }
    finally:
        stack_with_stub.scenario(mode="normal")


def test_capture_and_search_while_the_index_catches_up(stack_with_stub: StubStack) -> None:
    c = stack_with_stub.stack.client()
    made = [_capture(c, f"Made-up catch-up note {n}: the quince jam batch.") for n in range(20)]
    started = time.monotonic()
    found = _search(c, "quince jam")
    assert time.monotonic() - started < 3
    assert found["state"] in ("ok", "catching_up")
    _wait(
        stack_with_stub,
        lambda: set(made) <= {m["item"]["id"] for m in _search(c, "quince jam")["matches"]},
        "every note found by its words",
    )
