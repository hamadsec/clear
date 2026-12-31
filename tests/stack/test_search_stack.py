"""Search and Ask in the running stack, against the made-up OpenRouter (Phase 4 Tasks 3 and 6).

The api reaches the worker over `askline`, the worker reaches the stub over its internal egress
(tests/stack/compose.stub.yaml). Every byte captured here is made up (FR-21.10).
"""

import json
import math
import os
import random
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.stack.conftest import Stack, docker, free_host_memory, require_memory
from tests.stack.test_durability import (
    MIN_FREE_DURING_RUN,
    NFR_1_1_P95_S,
    STORES,
    check_stores,
    compose_mem_limit,
    p95,
    sample_memory,
    seed_from_env,
    start_load,
)
from tests.stack.test_import_stack import capture_times, latency, wait_for_memory, write_summary
from tests.stack.test_interpret_stack import (
    StubStack,
    _everything_sent,
    stub_stack,
    worker_lock_messages,
)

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


# --- Task 6: search and Ask on this PC (marked `pc`) -------------------------------------------
# Synthetic notes in English, Finnish and Urdu, about 4,000 characters each (about four passages
# a note), imported, then interpreted and indexed against the stub. The plan's size is a year's
# worth by count, 5,000 notes; this PC's free memory holds one fifth of it beside the owner's
# install (the 5,000-note run was stopped by memory, docs/measurements.md), as Phase 3 Task 11
# ran a quarter. CLEAR_TEST_TASK6_NOTES=5000 runs the full size on a PC with room for it. Run
# them alone, one stack at a time: `pytest tests/stack -m pc -k task6`. Every word below is made
# up (FR-21.10).

SEARCH_NOTES = int(os.environ.get("CLEAR_TEST_TASK6_NOTES") or 1_000)
NOTE_CHARS = 4_000
DAY_NS = 86_400 * 10**9
SPREAD_DAYS = 548  # captured over the last eighteen months: about two in three in the working set
BUILD_DEADLINE_S = 5_400
SETTLE_DEADLINE_S = 3_600
SEARCHES = 200
ASKS = 50
REBUILD_QUESTIONS = 20
NFR_1_3_P95_S = 3.0
STUB_BUILD = {"mode": "normal", "delay": 0.0, "facts": 3, "record_bodies": False}
STUB_MEASURE = {**STUB_BUILD, "delay": 0.2, "choose": [0, 1, 2]}

EN_OBJECTS = [
    "copper kettle", "garden hose", "blue umbrella", "spare key", "bicycle pump",
    "winter boots", "tax folder", "sewing kit", "fishing rod", "camping stove",
    "paint brushes", "tent pegs", "old camera", "chess set", "toolbox",
    "ladder", "picnic blanket", "flower seeds", "extension cord", "first aid kit",
]  # fmt: skip
EN_PLACES = [
    "attic", "garden shed", "hallway cupboard", "car boot", "kitchen drawer",
    "basement shelf", "garage", "spare room", "wardrobe", "porch",
]  # fmt: skip
FI_OBJECTS = [
    "kuparipannu", "puutarhaletku", "sateenvarjo", "vara-avain", "pyöräpumppu",
    "talvisaappaat", "veropaperit", "ompelulaatikko", "onkivapa", "retkikeitin",
]  # fmt: skip
FI_PLACES = [
    "ullakolla", "vajassa", "eteisen kaapissa", "auton takakontissa", "keittiön laatikossa",
    "kellarin hyllyllä", "autotallissa", "vierashuoneessa",
]  # fmt: skip
UR_OBJECTS = [
    "تانبے کی کیتلی", "باغ کا پائپ", "نیلی چھتری", "فالتو چابی", "سائیکل کا پمپ",
    "سردیوں کے جوتے", "ٹیکس کی فائل", "سلائی کا ڈبہ", "مچھلی کی ڈوری", "کیمپ کا چولہا",
]  # fmt: skip
UR_PLACES = [
    "اٹاری میں", "گودام میں", "الماری میں", "گاڑی کی ڈگی میں", "باورچی خانے کی دراز میں",
    "تہہ خانے کی شیلف پر",
]  # fmt: skip
FILL = {
    "en": "morning river stone window letter garden market quiet bread winter light road "
    "music paper table evening friend coffee train cloud".split(),
    "fi": "aamu joki kivi ikkuna kirje puutarha tori hiljainen leipä talvi valo tie musiikki "
    "paperi pöytä ilta ystävä kahvi juna pilvi".split(),
    "ur": "صبح دریا پتھر کھڑکی خط باغ بازار خاموش روٹی سردی روشنی سڑک موسیقی کاغذ میز شام "
    "دوست چائے ریل بادل".split(),
}
_LANGS = ("en", "fi", "ur")
_FOLDER = {"en": "notes", "fi": "muistiinpanot", "ur": "یادداشتیں"}

# The fixed made-up questions: 50, the first 20 asked again after the rebuild.
QUESTIONS = (
    [f"where is the {o} kept" for o in EN_OBJECTS]
    + [f"missä on {o}" for o in FI_OBJECTS]
    + [f"{o} کہاں رکھی ہے" for o in UR_OBJECTS]
    + [f"where did I put the {o}" for o in EN_OBJECTS[:10]]
)
# The fixed word searches: whole words, places, Finnish word parts (trigrams) and Urdu.
_TERMS = (
    EN_OBJECTS
    + EN_PLACES
    + FILL["en"][:10]
    + FI_OBJECTS
    + ["letku", "pannu", "saappaat", "avain", "keitin"]
    + FI_PLACES
    + FILL["fi"][:10]
    + UR_OBJECTS
    + UR_PLACES
    + FILL["ur"][:10]
)
WORD_SEARCHES = (_TERMS * (SEARCHES // len(_TERMS) + 1))[:SEARCHES]


def _fact_sentence(lang: str, i: int, rng: random.Random) -> str:
    if lang == "en":
        o, p = EN_OBJECTS[(i // 3) % len(EN_OBJECTS)], rng.choice(EN_PLACES)
        return f"The {o} is kept in the {p}."
    if lang == "fi":
        o, p = FI_OBJECTS[(i // 3) % len(FI_OBJECTS)], rng.choice(FI_PLACES)
        return f"{o.capitalize()} on {p}."
    o, p = UR_OBJECTS[(i // 3) % len(UR_OBJECTS)], rng.choice(UR_PLACES)
    return f"{o} {p} رکھی ہے۔"


def search_corpus(root: Path, *, notes: int, seed: int) -> int:
    """`notes` made-up notes of about NOTE_CHARS characters, one language each in turn, with one
    sentence saying where a made-up thing is kept; modified times spread over SPREAD_DAYS up to
    yesterday. Returns the characters written."""
    rng = random.Random(seed)  # noqa: S311 - made-up test data
    newest = time.time_ns() - DAY_NS
    total = 0
    for i in range(notes):
        lang = _LANGS[i % 3]
        words = FILL[lang]
        sentences: list[str] = []
        size = 0
        while size < NOTE_CHARS:
            s = " ".join(rng.choice(words) for _ in range(rng.randint(6, 12))) + "."
            sentences.append(s.capitalize() if lang != "ur" else s.replace(".", "۔"))
            size += len(s) + 1
        sentences.insert(rng.randrange(len(sentences)), _fact_sentence(lang, i, rng))
        text = f"Made-up note {i}.\n\n" + " ".join(sentences) + "\n"
        path = root / _FOLDER[lang] / f"made-up note {i}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        ns = newest - (notes - 1 - i) * SPREAD_DAYS * DAY_NS // notes
        os.utime(path, ns=(ns, ns))
        total += len(text)
    return total


class Sampler:
    """docker stats and host memory about every second, in a thread. Below the run floor it calls
    `on_trip` (stops the load) and the test fails at `stop()`: not a result, the PC was about to
    swap."""

    def __init__(self, s: Stack, on_trip: Callable[[], None] = lambda: None) -> None:
        self.s, self.on_trip = s, on_trip
        self.peaks: dict[str, float] = {}
        self.lowest_free = math.inf
        self.tripped: str | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            sample_memory(self.s, self.peaks)
            free = free_host_memory()
            if free is not None:
                self.lowest_free = min(self.lowest_free, free)
                if free < MIN_FREE_DURING_RUN:
                    self.tripped = f"only {free / 2**20:.0f} MB of host memory left"
                    self.on_trip()
                    return
            self._stop.wait(1.0)

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        self._thread.join(timeout=30)
        if self.tripped:
            pytest.fail(f"stopped: {self.tripped}. Not a result; the PC was about to swap.")
        out: dict[str, Any] = {k: round(v / 2**20, 1) for k, v in sorted(self.peaks.items())}
        out["lowest_host_free_mb"] = round(self.lowest_free / 2**20)
        return out


# Runs in the worker's container: index.db read-only.
INDEX_FACTS = """
import json
from pathlib import Path
from clear.db import open_db
ix = open_db(Path('/data/index/index.db'), readonly=True)
items, live = ix.execute("SELECT count(*), coalesce(sum(live), 0) FROM indexed_item").fetchone()
out = {
    "passages": ix.execute("SELECT count(*) FROM passage").fetchone()[0],
    "vectors": dict(ix.execute("SELECT vector, count(*) FROM passage GROUP BY vector").fetchall()),
    "items": items,
    "live_items": live,
    "bytes": {p.name: p.stat().st_size for p in Path('/data/index').iterdir() if p.is_file()},
}
print(json.dumps(out))
"""


# The next day's daily check, brought forward (0.4.2): the worker re-creates the word tables
# once deleted rows pass a fifth of the live ones, but only at its daily check, which a fresh
# stack ran on its empty index long before the corpus was read. Its mark goes; the worker runs
# the check at its next settled pass and writes the mark again. The drift is read either side.
WORD_DRIFT = """
import json, sys
from pathlib import Path
from clear.db import open_db, write_tx
from clear.search.indexer import word_drift
ix = open_db(Path('/data/index/index.db'))
if sys.argv[1] == 'clear':
    with write_tx(ix):
        ix.execute("DELETE FROM index_mark WHERE name = 'daily_check'")
mark = ix.execute("SELECT value FROM index_mark WHERE name = 'daily_check'").fetchone()
print(json.dumps({"drift": word_drift(ix), "checked": mark is not None}))
"""


def word_drift_now(s: Stack, action: str = "read") -> dict[str, Any]:
    done = s.compose("exec", "-T", "worker", "python", "-c", WORD_DRIFT, action)
    assert done.returncode == 0, done.stdout + done.stderr
    out: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return out


def next_daily_check(s: Stack, deadline_s: float = 600) -> dict[str, Any]:
    """Bring the daily check forward and wait for it; the word drift before and after."""
    before = word_drift_now(s, "clear")
    began = time.monotonic()
    while time.monotonic() - began < deadline_s:
        now = word_drift_now(s)
        if now["checked"]:
            return {"before": before["drift"], "after": now["drift"],
                    "check_s": round(time.monotonic() - began, 1)}  # fmt: skip
        time.sleep(5)
    raise AssertionError("the daily check did not run: " + s.logs("worker"))


def index_facts(s: Stack) -> dict[str, Any]:
    done = s.compose("exec", "-T", "worker", "python", "-c", INDEX_FACTS)
    assert done.returncode == 0, done.stdout + done.stderr
    out: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    size = sum(out["bytes"].values())
    out["mb_on_disk"] = round(size / 2**20, 1)
    out["kb_per_1000_passages"] = round(size / 1024 / max(1, out["passages"]) * 1000)
    out["working_set_share"] = round(out["live_items"] / max(1, out["items"]), 3)
    return out


def index_cli(s: Stack, *args: str) -> tuple[int, str]:
    done = s.clear("worker", "index", *args)
    text = (done.stdout + done.stderr).strip()
    print(f"$ clear index {' '.join(args)}  (exit {done.returncode})\n{text}", flush=True)
    return done.returncode, text


def settled(c: httpx.Client) -> tuple[bool, dict[str, Any]]:
    """Nothing due to be read, and search up to date with words and meaning."""
    body = c.get("/v1/status").json()
    ok = body["interpretation"] != "running" and body["search"] == "words and meaning"
    return ok, {k: body[k] for k in ("interpretation", "search")}


def wait_settled(stub: StubStack, deadline_s: float, what: str) -> float:
    began = time.monotonic()
    c = stub.stack.client()
    last = 0.0
    while time.monotonic() - began < deadline_s:
        try:
            ok, state = settled(c)
        except httpx.HTTPError as e:  # the api restarting: try again
            ok, state = False, {"error": type(e).__name__}
        if ok:
            return time.monotonic() - began
        if time.monotonic() - last > 60:
            last = time.monotonic()
            print(f"[{what}] {round(last - began)} s: {state}", flush=True)
        time.sleep(5)
    raise AssertionError(f"{what} did not settle in {deadline_s} s: " + stub.stack.logs("worker"))


def timed(call: Callable[[], httpx.Response]) -> tuple[float, httpx.Response]:
    started = time.perf_counter()
    r = call()
    return time.perf_counter() - started, r


def answer_of(body: dict[str, Any]) -> tuple[str, list[tuple[str, str, int, int]]]:
    """An answer by text, not by passage id: ids are made again by a rebuild."""
    quotes = [(q["item"]["id"], q["text"], q["start"], q["end"]) for q in body["quotes"]]
    return body["outcome"], quotes


def ask(c: httpx.Client, question: str) -> tuple[float, dict[str, Any]]:
    seconds, r = timed(lambda: c.post("/v1/ask", json={"question": question}))
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return seconds, body


def search(c: httpx.Client, q: str) -> float:
    seconds, r = timed(lambda: c.get("/v1/search", params={"q": q, "limit": 20}))
    assert r.status_code == 200, r.text
    return seconds


@dataclass
class Built:
    stub: StubStack
    seed: int
    summary: dict[str, Any]


@pytest.fixture(scope="module")
def task6(built: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Built]:
    """The corpus imported into a throwaway stack of its own, then read and indexed in full."""
    seed = seed_from_env()
    tmp = tmp_path_factory.mktemp("task6")
    src = tmp / "corpus"
    chars = search_corpus(src, notes=SEARCH_NOTES, seed=seed)
    print(f"corpus: {SEARCH_NOTES} notes, {chars:,} characters", flush=True)
    free = wait_for_memory("the Task 6 stack")
    with stub_stack(tmp, cap_usd=50.0) as stub:
        s = stub.stack
        stub.scenario(**STUB_BUILD)
        sampler = Sampler(s)
        began = time.monotonic()
        done = s.run_import(src, "run", "--name", f"task6 {uuid.uuid4().hex[:6]}", "--layer", "own",
                            "--yes")  # fmt: skip
        imported_s = time.monotonic() - began
        assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
        shutil.rmtree(src, ignore_errors=True)
        built_s = wait_settled(stub, BUILD_DEADLINE_S, "the corpus build")
        peaks = sampler.stop()
        summary: dict[str, Any] = {
            "seed": seed,
            "host_free_gib_before": round(free, 2),
            "corpus_notes": SEARCH_NOTES,
            "corpus_chars": chars,
            "import_s": round(imported_s, 1),
            "read_and_indexed_after_import_s": round(built_s, 1),
            "build_peaks_mb": peaks,
            "index_after_build": index_facts(s),
        }
        print(json.dumps(summary, indent=2), flush=True)
        yield Built(stub, seed, summary)


@pytest.mark.pc
def test_task6_nfr_1_3_search_and_ask_under_load(task6: Built, tmp_path: Path) -> None:
    stub, s = task6.stub, task6.stub.stack
    stub.scenario(**STUB_MEASURE)
    c = s.client()
    free_before = wait_for_memory("the search and Ask load")
    evidence = tmp_path / "load"
    evidence.mkdir()
    load = start_load(s, evidence, task6.seed)
    sampler = Sampler(s, on_trip=load.kill)
    searches: list[float] = []
    asks: list[float] = []
    outcomes: dict[str, int] = {}
    try:
        time.sleep(10)  # the load and the worker's indexing under way first
        began = time.time()
        for n, q in enumerate(WORD_SEARCHES):
            searches.append(search(c, q))
            if n % (SEARCHES // ASKS) == 0:
                seconds, body = ask(c, QUESTIONS[len(asks)])
                asks.append(seconds)
                outcomes[body["outcome"]] = outcomes.get(body["outcome"], 0) + 1
            assert load.proc.poll() is None, "the load stopped on its own"
        ended = time.time()
        load.stop()
    finally:
        load.kill()
        peaks = sampler.stop()
    captures = capture_times(load, began, ended)
    checked = check_stores(s, "api", load.prefix, STORES)
    checked |= check_stores(s, "worker", load.prefix, ("index",))
    locks = worker_lock_messages(s)
    summary: dict[str, Any] = {
        "seed": task6.seed,
        "host_free_gib_before": round(free_before, 2),
        "window_s": round(ended - began, 1),
        "word_search": latency(searches),
        "ask": latency(asks),
        "ask_outcomes": outcomes,
        "capture": {k: latency(v) for k, v in captures.items()},
        "captures_acknowledged": len(load.acknowledged()),
        "peaks_mb": peaks,
        "limits_mb": {svc: compose_mem_limit(s, svc) / 2**20 for svc in ("api", "worker")},
        "lock_messages": locks,
        "stores": checked,
        "index_after_load": index_facts(s),
    }
    write_summary(tmp_path, summary)

    assert len(searches) == SEARCHES and len(asks) == ASKS
    assert p95(searches) < NFR_1_3_P95_S, summary
    assert outcomes.get("answered", 0) > 0 and not outcomes.get("unavailable"), outcomes
    assert captures["text"] and captures["file"], summary
    assert p95(captures["text"]) < NFR_1_1_P95_S, summary
    assert p95(captures["file"]) < NFR_1_1_P95_S, summary
    assert not any(locks.values()), locks
    for store in (*STORES, "index"):
        assert checked[store]["integrity"] == ["ok"], (store, checked[store])
    assert checked["audit"]["verify"] is None


@pytest.mark.pc
def test_task6_fr_13_2_rebuild_on_the_stack(task6: Built, tmp_path: Path) -> None:
    stub, s = task6.stub, task6.stub.stack
    stub.scenario(**STUB_BUILD)  # the load's captures read and indexed: set-up, not measured
    drained_s = wait_settled(stub, SETTLE_DEADLINE_S, "the load's captures")
    stub.scenario(**STUB_MEASURE)
    c = s.client()
    before_facts = index_facts(s)
    cli = {
        "status": index_cli(s, "status"),
        "estimate": index_cli(s, "estimate"),
        "estimate --held": index_cli(s, "estimate", "--held"),
        "queue --held": index_cli(s, "queue", "--held"),
    }
    # The first query after a restart: api and worker started again, nothing warm.
    restarted = s.compose("restart", "api", "worker")
    assert restarted.returncode == 0, restarted.stderr
    s.wait_healthy()
    first_search = search(c, EN_OBJECTS[0])
    second_search = search(c, EN_OBJECTS[1])
    first_ask: float | None = None
    deadline = time.monotonic() + 120
    while first_ask is None and time.monotonic() < deadline:
        seconds, body = ask(c, QUESTIONS[0])
        if body["outcome"] != "unavailable":  # until the worker is listening on askline again
            first_ask = seconds
        else:
            time.sleep(1)
    assert first_ask is not None, "Ask did not come back after the restart"
    second_ask, _ = ask(c, QUESTIONS[1])

    daily = next_daily_check(s)
    print(f"[daily check] word drift (deleted, live): {daily}", flush=True)
    before = [answer_of(ask(c, q)[1]) for q in QUESTIONS[:REBUILD_QUESTIONS]]
    # FR-13.2: the index is derived. Its volume goes; the worker makes it again from base. The
    # api mounts the volume too, so both stop and their containers go before it can be removed.
    for args in (("stop", "worker", "api"), ("rm", "-f", "worker", "api")):
        done = s.compose(*args)
        assert done.returncode == 0, done.stderr
    gone = docker("volume", "rm", f"{s.name}_index")
    assert gone.returncode == 0, gone.stderr
    sampler = Sampler(s)
    began = time.monotonic()
    up = s.compose("up", "-d", "--wait", "--wait-timeout", "180")
    assert up.returncode == 0, up.stderr + s.logs()
    s.wait_healthy()
    wait_settled(stub, SETTLE_DEADLINE_S, "the rebuild")
    rebuild_s = time.monotonic() - began  # from the start, the api's own start included
    peaks = sampler.stop()
    after = [answer_of(ask(c, q)[1]) for q in QUESTIONS[:REBUILD_QUESTIONS]]
    after_facts = index_facts(s)
    # The owner's own way to rebuild: refused over $0.05 without --yes, then done.
    refused = index_cli(s, "rebuild")
    rebuilt = index_cli(s, "rebuild", "--yes")
    status_after = index_cli(s, "status")
    summary: dict[str, Any] = {
        "seed": task6.seed,
        "load_captures_read_and_indexed_s": round(drained_s, 1),
        "index_before": before_facts,
        "first_search_after_restart_s": round(first_search, 3),
        "second_search_s": round(second_search, 3),
        "first_ask_after_restart_s": round(first_ask, 3),
        "second_ask_s": round(second_ask, 3),
        "daily_check_word_drift": daily,
        "rebuild_s": round(rebuild_s, 1),
        "rebuild_peaks_mb": peaks,
        "index_after": after_facts,
        "answered_before": sum(1 for o, _ in before if o == "answered"),
        "same_answers": sum(1 for a, b in zip(before, after, strict=True) if a == b),
        "cli": {k: v[0] for k, v in cli.items()}
        | {"rebuild": refused[0], "rebuild --yes": rebuilt[0], "status after": status_after[0]},
    }
    write_summary(tmp_path, summary)

    assert summary["answered_before"] >= REBUILD_QUESTIONS * 3 // 4, before
    assert after == before
    assert after_facts["passages"] == before_facts["passages"]
    assert after_facts["vectors"] == before_facts["vectors"]
    assert all(code == 0 for code, _ in cli.values()), cli
    assert refused[0] == 2 and "--yes" in refused[1]
    assert rebuilt[0] == 0 and status_after[1].startswith("Search index: catching up")
