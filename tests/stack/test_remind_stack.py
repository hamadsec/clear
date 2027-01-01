"""The daily phone reminder in the running stack (Phase 5 Task 5), against two stubs.

The worker derives with the made-up OpenRouter (compose.stub.yaml) and sends to a made-up push
service (compose.push.yaml, tests/stack/push_stub.py), which plays one phone: it decrypts each
message with that phone's throwaway keys and records it. The push key is made by
`python -m clear push new-key` into a throwaway file, as an owner would make theirs. No real
push service, phone or key is involved, and every byte captured here is made up (FR-21.10).
"""

import json
import os
import random
import shutil
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.stack.conftest import (
    ENGINE_IMAGE,
    TEST_CONFIG,
    Stack,
    bring_up,
    docker,
    make_project,
    require_memory,
)
from tests.stack.test_durability import (
    NFR_1_1_P95_S,
    STORES,
    check_stores,
    compose_mem_limit,
    p95,
    seed_from_env,
    start_load,
)
from tests.stack.test_import_stack import capture_times, latency, wait_for_memory, write_summary
from tests.stack.test_interpret_stack import (
    BASE_URL,
    STUB_KEY,
    STUB_OVERRIDE,
    STUB_SCRIPT,
    worker_lock_messages,
)
from tests.stack.test_search_stack import Sampler

HERE = Path(__file__).resolve().parent
PUSH_SCRIPT = HERE / "push_stub.py"
PUSH_OVERRIDE = HERE / "compose.push.yaml"
MARKER = "zq-remind-marker-5521"
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def day_words(d: date) -> str:
    return f"{DAYS[d.weekday()]} {d.day} {MONTHS[d.month - 1]} {d.year}"


@dataclass
class PushStack:
    stack: Stack
    push_dir: Path

    def pushes(self) -> list[dict[str, Any]]:
        path = self.push_dir / "pushes.jsonl"
        if not path.exists():
            return []
        text = path.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def subscription(self) -> dict[str, Any]:
        sub: dict[str, Any] = json.loads((self.push_dir / "subscription.json").read_text("utf-8"))
        return sub

    def ops(self, sql: str) -> list[list[Any]]:
        """Rows of one read-only query on ops.db, through the api's container."""
        code = (
            "import json,sqlite3,sys;"
            "c=sqlite3.connect('file:/data/ops/ops.db?mode=ro',uri=True);"
            "print(json.dumps([list(r) for r in c.execute(sys.stdin.read())]))"
        )
        done = self.stack.compose("exec", "-T", "api", "python", "-c", code, input_text=sql)
        assert done.returncode == 0, done.stdout + done.stderr
        rows: list[list[Any]] = json.loads(done.stdout.strip().splitlines()[-1])
        return rows


def new_push_key(folder: Path) -> Path:
    """A throwaway VAPID key from `push new-key`, its standard output redirected to a file."""
    done = docker(
        "run", "--rm", "--network", "none", "--entrypoint", "python", ENGINE_IMAGE,
        "-m", "clear", "push", "new-key",
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("-----BEGIN PRIVATE KEY-----")
    path = folder / "push_key.pem"
    path.write_text(done.stdout, encoding="ascii")
    path.chmod(0o644)  # read by uid 10001 inside the container; throwaway key only
    return path


def _wait(s: Stack, until: Any, what: str, deadline_s: float = 180) -> None:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        if until():
            return
        time.sleep(1)
    raise AssertionError(f"{what} did not happen: " + s.logs("worker"))


@contextmanager
def push_stack(tmp: Path, cap_usd: float = 1.0) -> Iterator[PushStack]:
    """A whole throwaway stack whose worker talks to both stubs, signed in, a cap set, the
    worker's public key and the stub's subscription ready."""
    stub_dir, push_dir = tmp / "stub-data", tmp / "push-data"
    for folder in (stub_dir, push_dir):
        folder.mkdir()
        folder.chmod(0o777)  # written by uid 10001 inside the stubs' containers; throwaway
    s = make_project(
        tmp,
        CLEAR_TEST_STUB_DIR=str(stub_dir),
        CLEAR_TEST_STUB_SCRIPT=str(STUB_SCRIPT),
        CLEAR_TEST_PUSH_DIR=str(push_dir),
        CLEAR_TEST_PUSH_SCRIPT=str(PUSH_SCRIPT),
    )
    s.env["CLEAR_PUSH_KEY_FILE"] = str(new_push_key(tmp))
    s.files += ["-f", str(STUB_OVERRIDE), "-f", str(PUSH_OVERRIDE)]
    for var in ("CLEAR_OPENROUTER_KEY_FILE", "CLEAR_OPENROUTER_KEY_2_FILE"):
        Path(s.env[var]).write_text(STUB_KEY, encoding="ascii")  # made up; only the stub sees it
    (stub_dir / "scenario.json").write_text(json.dumps({"mode": "normal"}), encoding="utf-8")
    (stub_dir / "scenario.json").chmod(0o644)
    Path(s.env["CLEAR_CONFIG"]).write_text(
        TEST_CONFIG
        + f'\n[interpret]\nbase_url = "{BASE_URL}"\n'
        + "\n[push]\nallow_test_host = true\n",
        encoding="utf-8",
    )
    try:
        bring_up(s)
        c = s.client()
        body = c.get("/v1/settings/interpretation").json()
        settings = {k: body[k] for k in ("points", "policy", "layers")} | {"cap_usd": cap_usd}
        assert c.put("/v1/settings/interpretation", json=settings).status_code == 200
        _wait(s, lambda: c.get("/v1/push/key").json()["public_key"], "the worker's public key")
        _wait(s, lambda: (push_dir / "subscription.json").exists(), "the stub's subscription")
        yield PushStack(s, push_dir)
    finally:
        s.down()


@pytest.fixture(scope="module")
def stack_with_stubs(built: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[PushStack]:
    require_memory()
    with push_stack(tmp_path_factory.mktemp("remind-stack")) as ps:
        yield ps


def _minute_ahead(minutes: int = 1) -> datetime:
    """Now plus `minutes`, moved past midnight first if the day would change meanwhile."""
    now = datetime.now(UTC)
    if now.hour == 23 and now.minute >= 59 - minutes - 4:
        time.sleep((60 - now.minute) * 60 - now.second + 5)
        now = datetime.now(UTC)
    return now + timedelta(minutes=minutes)


def test_daily_reminder_end_to_end(stack_with_stubs: PushStack) -> None:
    ps = stack_with_stubs
    s, c = ps.stack, ps.stack.client()
    assert c.post("/v1/push/subscriptions", json=ps.subscription()).status_code == 201
    due = (datetime.now(UTC) + timedelta(days=2)).date()
    note = f"Made-up electricity bill MUST-DO-MARKER due {due.isoformat()} {MARKER}"
    r = c.post("/v1/captures", data={"text": note})
    assert r.status_code == 201, r.text

    def entered() -> bool:
        actions = c.get("/v1/today").json()["actions"]
        return any(a["state"] == "open" and a["due_on"] == due.isoformat() for a in actions)

    _wait(s, entered, "the bill entering the action space by the external rule")
    at = _minute_ahead()
    r = c.put("/v1/settings/reminder", json={"on": True, "time": at.strftime("%H:%M")})
    assert r.status_code == 200, r.text
    assert c.get("/v1/status").json()["reminders"] == f"on at {at.strftime('%H:%M')}"
    _wait(s, lambda: ps.pushes(), "the daily message", deadline_s=150)
    time.sleep(10)  # several more worker cycles (2 s each): still exactly one
    (got,) = ps.pushes()
    assert got["token_ok"], got["token_problem"]
    assert got["payload"] == {
        "title": "Clear",
        "body": f"Something in Clear is dated for {day_words(due)}.",
        "url": "/#/today",
    }
    headers = {k.lower(): v for k, v in got["headers"].items()}
    assert headers["ttl"] == "43200" and headers["urgency"] == "normal"
    assert headers["topic"] == "clear-daily" and headers["content-encoding"] == "aes128gcm"
    everything = json.dumps(got)
    assert MARKER not in everything and "electricity" not in everything
    local_day = at.date().isoformat()
    rows = ps.ops("SELECT kind, outcome, sent, local_day FROM notice WHERE kind = 'daily'")
    assert rows == [["daily", "sent", 1, local_day]]
    runs = ps.ops("SELECT detail FROM run WHERE service = 'worker' AND kind = 'remind'")
    assert runs and MARKER not in json.dumps(runs) and "push-stub" not in json.dumps(runs)
    assert "push-stub" not in s.logs("worker") and MARKER not in s.logs("worker")


def test_capture_unaffected_while_the_reminder_runs(stack_with_stubs: PushStack) -> None:
    ps = stack_with_stubs
    s, c = ps.stack, ps.stack.client()
    assert c.post("/v1/push/subscriptions", json=ps.subscription()).status_code == 201
    before = len(ps.pushes())
    statuses: list[int] = []
    stop = threading.Event()

    def capture() -> None:
        with httpx.Client(base_url=s.base, headers=dict(c.headers), timeout=30) as cc:
            n = 0
            while not stop.is_set():
                r = cc.post("/v1/captures", data={"text": f"made-up note during a push {n}"})
                statuses.append(r.status_code)
                n += 1
                time.sleep(0.2)

    t = threading.Thread(target=capture)
    t.start()
    try:
        time.sleep(2)
        assert c.post("/v1/push/test").status_code == 202
        _wait(s, lambda: len(ps.pushes()) > before, "the test message", deadline_s=60)
        time.sleep(2)
    finally:
        stop.set()
        t.join(timeout=60)
    assert statuses and set(statuses) == {201}
    assert ps.pushes()[-1]["token_ok"]
    assert "topic" not in {k.lower() for k in ps.pushes()[-1]["headers"]}


def test_service_worker_and_manifest_are_served_fresh(stack_with_stubs: PushStack) -> None:
    """Caddy sends the service worker and the manifest with `Cache-Control: no-cache`, under
    the same `default-src 'self'` policy as the page; the icons are there."""
    with httpx.Client(base_url=stack_with_stubs.stack.base, timeout=30) as c:
        for path in ("/sw.js", "/manifest.webmanifest"):
            r = c.get(path)
            assert r.status_code == 200, path
            assert r.headers["cache-control"] == "no-cache", path
            assert r.headers["content-security-policy"] == "default-src 'self'", path
        assert "showNotification" in c.get("/sw.js").text
        assert c.get("/manifest.webmanifest").json()["display"] == "standalone"
        for icon in ("/icon-192.png", "/icon-512.png", "/apple-touch-icon.png"):
            r = c.get(icon)
            assert r.status_code == 200 and r.content.startswith(b"\x89PNG"), icon
        page = c.get("/").text
        assert 'rel="manifest"' in page and 'rel="apple-touch-icon"' in page


# --- Phase 5 Task 7: the gate and the reminder on this PC, under a capture load -----------------
#
# 1,000 made-up notes (English, Finnish and Urdu), about a third with a promise or a date on a
# line of its own, are imported and read against the stub, so the gate has a corpus to gate:
# one fifth of the 5,000 Phase 4 planned, the size Phase 4 could hold in this PC's memory
# (CLEAR_TEST_TASK7_NOTES changes it). Then, with load.py capturing without pause (the worker
# reading, indexing and gating the load's own captures), the gate runs a recheck over
# everything, and the daily message goes to three made-up phones at the push stub. The load runs
# for that window only: it captures faster than a worker at 0.2 s a call can read, so nothing
# waits for the worker to catch up while it runs. Run it alone:
# `pytest tests/stack -m pc -k task7`. Every word here is made up (FR-21.10).

TASK7_NOTES = int(os.environ.get("CLEAR_TEST_TASK7_NOTES") or 1_000)
TASK7_BUILD_S = 5_400
TASK7_STUB_BUILD = {"mode": "normal", "delay": 0.0, "facts": 3, "record_bodies": False}
TASK7_STUB_MEASURE = {**TASK7_STUB_BUILD, "delay": 0.2}
TASK7_PHONES = 3
TASK7_GATE_CYCLES = 20

_T7_FILL = {
    "en": "morning river stone window letter garden market quiet bread winter light road "
    "music paper table evening friend coffee train cloud".split(),
    "fi": "aamu joki kivi ikkuna kirje puutarha tori hiljainen leipä talvi valo tie musiikki "
    "paperi pöytä ilta ystävä kahvi juna pilvi".split(),
    "ur": "صبح دریا پتھر کھڑکی خط باغ بازار خاموش روٹی سردی روشنی سڑک موسیقی کاغذ میز شام "
    "دوست چائے ریل بادل".split(),
}
_T7_LEAD = {
    "MUST-DO-MARKER": {"en": "Made-up water bill", "fi": "Keksitty vesilasku",
                       "ur": "فرضی پانی کا بل"},
    "WAITING-MARKER": {"en": "Made-up reply from Anna", "fi": "Keksitty vastaus Annalta",
                       "ur": "انا کا فرضی جواب"},
    "CHOICE-MARKER": {"en": "Made-up choice of flat", "fi": "Keksitty asunnon valinta",
                      "ur": "فرضی فلیٹ کا انتخاب"},
}  # fmt: skip
_T7_LANGS = ("en", "fi", "ur")
_T7_FOLDER = {"en": "notes", "fi": "muistiinpanot", "ur": "یادداشتیں"}


def _t7_marker(i: int) -> str | None:
    """About a third of the notes: a bill with a date, a reply awaited with a date, a choice."""
    return {0: "MUST-DO-MARKER", 3: "WAITING-MARKER", 6: "CHOICE-MARKER"}.get(i % 9)


def _t7_text(i: int, rng: Any, today: date) -> str:
    lang = _T7_LANGS[i % 3]
    words = _T7_FILL[lang]
    lines = [f"Made-up note {i}."]
    for _ in range(rng.randint(3, 6)):
        lines.append(" ".join(rng.choice(words) for _ in range(rng.randint(6, 12))))
    marker = _t7_marker(i)
    if marker:
        line = f"{_T7_LEAD[marker][lang]} {marker}"
        if marker != "CHOICE-MARKER":  # the first bill falls tomorrow: something to name
            line += f" {(today + timedelta(days=1 if i == 0 else rng.randint(1, 60))).isoformat()}"
        lines.insert(rng.randrange(1, len(lines) + 1), line)
    return "\n".join(lines) + "\n"


def task7_corpus(root: Path, *, notes: int, seed: int) -> int:
    """`notes` made-up notes, one language each in turn; returns how many hold a marker."""
    rng = random.Random(seed)  # noqa: S311 - made-up test data
    today = datetime.now(UTC).date()
    for i in range(notes):
        path = root / _T7_FOLDER[_T7_LANGS[i % 3]] / f"made-up note {i}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_t7_text(i, rng, today), encoding="utf-8")
    return sum(1 for i in range(notes) if _t7_marker(i))


# Runs in the worker's container: `actions recheck` as the owner runs it, timed around
# recheck_all alone (no interpreter start-up in the figure).
T7_RECHECK = """
import json, time
from clear import __main__ as m
began = time.perf_counter()
rc = m._actions_recheck()
print(json.dumps({"seconds": time.perf_counter() - began, "exit": rc}))
"""


# Runs in the worker's container, beside the worker's own loop: `cycles` gate cycles, one
# every two seconds (the test's cycle), each timed around gate_cycle alone. The worker records
# a run only for a pass that changed an action, so its own runs miss the cycles that had items
# to look at and changed nothing (the load's notes hold no promise); this times every cycle.
T7_GATE = """
import json, sys, time
from datetime import UTC, datetime
from clear import __main__ as m
from clear.actions.gate import gate_cycle
from clear.audit import AuditLog
from clear.config import load_config
from clear.stores import Store
cfg = load_config()
h, o, a = (m._store(cfg, s) for s in (Store.HOLDINGS, Store.OPS, Store.AUDIT))
out = []
for _ in range(int(sys.argv[1])):
    began = time.perf_counter()
    r = gate_cycle(h, o, AuditLog(a, "worker"), datetime.now(UTC), cfg.timezone)
    out.append([round(time.perf_counter() - began, 4), r.items])
    time.sleep(2)
print(json.dumps(out))
"""


def gate_cycles_timed(ps: PushStack, cycles: int) -> dict[str, Any]:
    done = ps.stack.compose("exec", "-T", "worker", "python", "-c", T7_GATE, str(cycles))
    assert done.returncode == 0, done.stdout + done.stderr
    rows: list[list[float]] = json.loads(done.stdout.strip().splitlines()[-1])
    return {
        "cycles": len(rows),
        "items_looked_at": [int(n) for _, n in rows],
        "seconds": latency([t for t, _ in rows]),
    }


def _iso(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def gate_runs(ps: PushStack, since: str) -> dict[str, Any]:
    """The worker's `actions` runs since `since`: one per loop pass that gated anything (its
    cycles until nothing was left or a cycle's time passed, and the daily recheck if due)."""
    rows = ps.ops(
        "SELECT started_at, finished_at, detail FROM run WHERE service = 'worker' "  # noqa: S608
        f"AND kind = 'actions' AND started_at >= '{since}' AND finished_at IS NOT NULL"
    )
    seconds = [(_iso(b) - _iso(a)).total_seconds() for a, b, _ in rows]
    items = [int(json.loads(d or "{}").get("items", 0)) for _, _, d in rows]
    return {"runs": len(rows), "items_gated": sum(items), "seconds": latency(seconds)}


def recheck_timed(ps: PushStack) -> dict[str, Any]:
    done = ps.stack.compose("exec", "-T", "worker", "python", "-c", T7_RECHECK)
    assert done.returncode == 0, done.stdout + done.stderr
    out: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    out["seconds"] = round(out["seconds"], 3)
    return out


def cli_run(ps: PushStack, service: str, *args: str) -> tuple[int, str]:
    done = ps.stack.clear(service, *args)
    text = (done.stdout + done.stderr).strip()
    print(f"$ clear {' '.join(args)}  (exit {done.returncode})\n{text}", flush=True)
    return done.returncode, text


# Runs in the worker's container: how many items are still to be read (none read yet, or
# waiting). The status line alone is not enough: just after an import it says "idle" until
# the worker has seen the new items.
UNREAD = """
from pathlib import Path
from clear.db import open_db
h = open_db(Path('/data/holdings/holdings.db'), readonly=True)
print(h.execute(
    "SELECT count(*) FROM item i LEFT JOIN interpret_state s ON s.item_id = i.id "
    "WHERE i.layer != 'locked' AND (s.status IS NULL OR s.status IN ('waiting', 'held'))"
).fetchone()[0])
"""


def gate_settled(ps: PushStack) -> bool:
    done = ps.stack.compose("exec", "-T", "worker", "python", "-c", UNREAD)
    if done.returncode != 0 or int(done.stdout.strip().splitlines()[-1]) > 0:
        return False
    body = ps.stack.client().get("/v1/status").json()
    return body["interpretation"] != "running" and body["actions"] == "up to date"


def wait_gate_settled(ps: PushStack, deadline_s: float, what: str) -> float:
    began = time.monotonic()
    last = began
    while time.monotonic() - began < deadline_s:
        try:
            if gate_settled(ps):
                return time.monotonic() - began
        except httpx.HTTPError:
            pass
        if time.monotonic() - last > 60:
            last = time.monotonic()
            print(f"[{what}] {round(last - began)} s", flush=True)
        time.sleep(5)
    raise AssertionError(f"{what} did not settle in {deadline_s} s: " + ps.stack.logs("worker"))


def _stub_scenario(ps: PushStack, values: dict[str, Any]) -> None:
    path = Path(ps.stack.env["CLEAR_TEST_STUB_DIR"]) / "scenario.json"
    path.write_text(json.dumps(values), encoding="utf-8")
    path.chmod(0o644)


@dataclass
class Task7:
    ps: PushStack
    seed: int
    summary: dict[str, Any]


@pytest.fixture(scope="module")
def task7(built: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Task7]:
    """The corpus imported into a throwaway stack of its own, read, indexed and gated in full."""
    seed = seed_from_env()
    tmp = tmp_path_factory.mktemp("task7")
    src = tmp / "corpus"
    marked = task7_corpus(src, notes=TASK7_NOTES, seed=seed)
    free = wait_for_memory("the Task 7 stack")
    with push_stack(tmp, cap_usd=50.0) as ps:
        s = ps.stack
        _stub_scenario(ps, TASK7_STUB_BUILD)
        since = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
        sampler = Sampler(s)
        began = time.monotonic()
        done = s.run_import(src, "run", "--name", f"task7 {uuid.uuid4().hex[:6]}", "--layer",
                            "own", "--yes")  # fmt: skip
        assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
        imported_s = time.monotonic() - began
        queued = cli_run(ps, "api", "interpret", "queue", "--all")
        shutil.rmtree(src, ignore_errors=True)
        built_s = wait_gate_settled(ps, TASK7_BUILD_S, "the corpus build")
        peaks = sampler.stop()
        summary: dict[str, Any] = {
            "seed": seed,
            "host_free_gib_before": round(free, 2),
            "corpus_notes": TASK7_NOTES,
            "notes_with_a_marker": marked,
            "import_s": round(imported_s, 1),
            "queue_all_exit": queued[0],
            "read_indexed_and_gated_after_import_s": round(built_s, 1),
            "build_gate_runs": gate_runs(ps, since),
            "build_peaks_mb": peaks,
        }
        print(json.dumps(summary, indent=2), flush=True)
        yield Task7(ps, seed, summary)


HOLDINGS_COUNTS = """
import json
from pathlib import Path
from clear.db import open_db
h = open_db(Path('/data/holdings/holdings.db'), readonly=True)
print(json.dumps({
    "items": h.execute("SELECT count(*) FROM item").fetchone()[0],
    "actions_by_state": dict(h.execute("SELECT state, count(*) FROM action GROUP BY state")),
}))
"""


def holdings_counts(ps: PushStack) -> dict[str, Any]:
    """Counts for the measurement record only; no route of Clear's shows them (FR-20.34)."""
    done = ps.stack.compose("exec", "-T", "worker", "python", "-c", HOLDINGS_COUNTS)
    assert done.returncode == 0, done.stdout + done.stderr
    out: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return out


@pytest.mark.pc
def test_task7_gate_and_reminder_under_load(task7: Task7, tmp_path: Path) -> None:
    ps, s = task7.ps, task7.ps.stack
    c = s.client()
    before = holdings_counts(ps)
    quiet_recheck = recheck_timed(ps)  # over the whole corpus, nothing else running
    _stub_scenario(ps, TASK7_STUB_MEASURE)
    sub = ps.subscription()
    for n in range(TASK7_PHONES):  # three made-up phones, all played by the stub
        phone = sub | {"endpoint": sub["endpoint"] + ("" if n == 0 else f"-{n}")}
        assert c.post("/v1/push/subscriptions", json=phone).status_code == 201
    free_before = wait_for_memory("the Task 7 load")
    evidence = tmp_path / "load"
    evidence.mkdir()
    load = start_load(s, evidence, task7.seed)
    sampler = Sampler(s, on_trip=load.kill)
    try:
        time.sleep(10)  # the load under way first
        began = time.time()
        since = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
        loaded_recheck = recheck_timed(ps)
        loaded_cycles = gate_cycles_timed(ps, TASK7_GATE_CYCLES)
        peaks_recheck = dict(sampler.peaks)
        at = _minute_ahead(3)  # two minutes or more of gate cycles under the load first
        r = c.put("/v1/settings/reminder", json={"on": True, "time": at.strftime("%H:%M")})
        assert r.status_code == 200, r.text
        _wait(s, lambda: len(ps.pushes()) >= TASK7_PHONES, "three daily messages", 330)
        time.sleep(10)  # several more worker cycles: still one notice, three messages
        ended = time.time()
        assert load.proc.poll() is None, "the load stopped on its own"
        load.stop()
        cycles = gate_runs(ps, since)
        worker_runs = ps.ops(
            "SELECT kind, count(*) FROM run WHERE service = 'worker' "  # noqa: S608
            f"AND started_at >= '{since}' GROUP BY kind"
        )
    finally:
        load.kill()
        peaks = sampler.stop()
    captures = capture_times(load, began, ended)
    notices = ps.ops("SELECT kind, outcome, sent, failed, local_day, at FROM notice")
    remind = ps.ops(
        "SELECT started_at, finished_at FROM run WHERE service = 'worker' AND kind = 'remind'"
    )
    due_at = at.replace(second=0, microsecond=0)
    checked = check_stores(s, "api", load.prefix, STORES)
    checked |= check_stores(s, "worker", load.prefix, ("index",))
    locks = worker_lock_messages(s)
    cli = {
        "actions status": cli_run(ps, "worker", "actions", "status"),
        "actions recheck": cli_run(ps, "worker", "actions", "recheck"),
        "interpret estimate --actions": cli_run(ps, "worker", "interpret", "estimate", "--actions"),
        "interpret queue --actions": cli_run(ps, "api", "interpret", "queue", "--actions"),
    }
    summary: dict[str, Any] = {
        "seed": task7.seed,
        "build": task7.summary,
        "holdings_before_load": before,
        "host_free_gib_before_load": round(free_before, 2),
        "recheck_all_quiet": quiet_recheck,
        "recheck_all_under_load": loaded_recheck,
        "gate_cycles_under_load": loaded_cycles,
        "worker_gate_runs_under_load": cycles,
        "worker_runs_under_load": dict(worker_runs),
        "peaks_to_gate_mb": {k: round(v / 2**20, 1) for k, v in sorted(peaks_recheck.items())},
        "peaks_whole_window_mb": peaks,
        "limits_mb": {svc: compose_mem_limit(s, svc) / 2**20 for svc in ("api", "worker")},
        "reminder": {
            "due_at": due_at.isoformat(),
            "runs": remind,
            "run_s": [round((_iso(b) - _iso(a)).total_seconds(), 3) for a, b in remind if b],
            "due_to_finished_s": [
                round((_iso(b) - due_at).total_seconds(), 3) for _, b in remind if b
            ],  # fmt: skip
            "pushes": len(ps.pushes()),
            "tokens_ok": all(p["token_ok"] for p in ps.pushes()),
        },
        "notices": notices,
        "window_s": round(ended - began, 1),
        "capture": {k: latency(v) for k, v in captures.items()},
        "captures_acknowledged": len(load.acknowledged()),
        "lock_messages": locks,
        "stores": checked,
        "holdings_after": holdings_counts(ps),
        "cli": {k: v[0] for k, v in cli.items()},
        "cli_text": {k: v[1] for k, v in cli.items()},
    }
    write_summary(tmp_path, summary)

    assert quiet_recheck["exit"] == 0 and loaded_recheck["exit"] == 0
    assert loaded_cycles["cycles"] == TASK7_GATE_CYCLES, summary
    assert captures["text"] and captures["file"], summary
    assert p95(captures["text"]) < NFR_1_1_P95_S, summary
    assert p95(captures["file"]) < NFR_1_1_P95_S, summary
    assert not any(locks.values()), locks
    for store in (*STORES, "index"):
        assert checked[store]["integrity"] == ["ok"], (store, checked[store])
    assert checked["audit"]["verify"] is None
    daily = [n for n in notices if n[0] == "daily"]
    assert len(daily) == 1 and daily[0][1] == "sent" and daily[0][2] == TASK7_PHONES, notices
    assert len(ps.pushes()) == TASK7_PHONES and summary["reminder"]["tokens_ok"]
    assert all(code == 0 for code, _ in cli.values()), cli
