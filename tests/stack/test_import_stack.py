"""The import through its one-shot Compose service, driven from the host.

Its own throwaway project (pre-flight F23): importing corpora into the shared session stack
would change the item counts other stack tests rely on. Every byte imported is made up.
"""

import hashlib
import json
import math
import os
import random
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from tests.stack.conftest import (
    MIN_FREE_BYTES,
    ROOT,
    Stack,
    bring_up,
    docker,
    free_host_memory,
    make_project,
    report_memory,
    require_memory,
)
from tests.stack.corpus import CorpusFacts, make_corpus
from tests.stack.test_durability import (
    MIN_FREE_DURING_RUN,
    NFR_1_1_P95_S,
    STORES,
    Load,
    check_stores,
    count_in_logs,
    p95,
    pause,
    run_backup,
    sample_memory,
    seed_from_env,
    start_load,
)

NOT_SELECTED = "not selected for this batch"

_BATCHES = """
import json, sqlite3
c = sqlite3.connect('file:/data/holdings/holdings.db?mode=ro', uri=True)
rows = c.execute(
    "SELECT b.id, b.name, b.status, b.found, b.imported, b.skipped, b.failed, "
    "(SELECT count(*) FROM import_entry e WHERE e.batch_id = b.id AND e.outcome = 'skipped' "
    "AND e.reason NOT LIKE '{ns}%') FROM import_batch b ORDER BY b.started_at"
).fetchall()
print(json.dumps(rows))
""".replace("{ns}", NOT_SELECTED)

_ENTRIES = """
import json, sqlite3, sys
c = sqlite3.connect('file:/data/holdings/holdings.db?mode=ro', uri=True)
rows = c.execute(
    "SELECT e.rel_path, e.mtime_ns FROM import_entry e JOIN import_batch b ON b.id = e.batch_id "
    "WHERE b.name = ?", (sys.argv[1],)
).fetchall()
print(json.dumps(rows, ensure_ascii=True))
"""


@pytest.fixture(scope="module")
def imp(built: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    """A throwaway project with only the api running; `down -v` afterwards."""
    require_memory()
    s = make_project(tmp_path_factory.mktemp("import-stack"))
    try:
        up = s.compose("up", "-d", "--wait", "--wait-timeout", "180", "api")
        assert up.returncode == 0, up.stderr + s.logs()
        yield s
        report_memory("after the import tests")
    finally:
        s.down()


def reports_dir(stack: Stack) -> Path:
    return Path(stack.env["CLEAR_IMPORT_REPORTS"])


def batches(stack: Stack) -> dict[str, dict[str, int | str]]:
    done = stack.compose("exec", "-T", "api", "python", "-c", _BATCHES)
    assert done.returncode == 0, done.stderr
    keys = ("id", "name", "status", "found", "imported", "skipped", "failed", "real")
    return {row[1]: dict(zip(keys, row, strict=True)) for row in json.loads(done.stdout)}


def entries(stack: Stack, name: str) -> dict[str, int]:
    done = stack.compose("exec", "-T", "api", "python", "-c", _ENTRIES, name)
    assert done.returncode == 0, done.stderr
    return {rel: ns for rel, ns in json.loads(done.stdout)}


def counts_from(stack: Stack, files: str, notes: str) -> dict[str, int]:
    """Both batches over one folder, reconciled to the whole of it."""
    all_ = batches(stack)
    a, b = all_[files], all_[notes]
    assert a["status"] == b["status"] == "complete", (a, b)
    assert a["found"] == b["found"] and a["real"] == b["real"]
    # Each batch lists every file: what the other batch takes is "not selected" here.
    assert a["skipped"] == int(a["real"]) + int(b["imported"])
    assert b["skipped"] == int(b["real"]) + int(a["imported"])
    return {
        "files": int(a["found"]),
        "others_imported": int(a["imported"]),
        "notes_imported": int(b["imported"]),
        "skipped_real": int(a["real"]),
        "failed": int(a["failed"]) + int(b["failed"]),
    }


def tree(root: Path) -> dict[str, tuple[int, int]]:
    return {
        p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns)
        for p in root.rglob("*")
        if p.is_file()
    }


@pytest.mark.pc
def test_import_through_the_service(imp: Stack, tmp_path: Path) -> None:
    src = tmp_path / "src"
    facts = make_corpus(src, notes=40, files=10, seed=1)
    before = tree(src)
    tag = uuid.uuid4().hex[:6]
    est = imp.run_import(src, "estimate", "--only", "documents,photos,audio,other")
    assert est.returncode == 0, est.stdout + est.stderr
    assert f"{facts.files} files in the folder" in est.stdout
    print(est.stdout)
    a = imp.run_import(
        src, "run", "--name", f"files {tag}", "--layer", "external",
        "--only", "documents,photos,audio,other", "--yes",
    )  # fmt: skip
    b = imp.run_import(
        src, "run", "--name", f"notes {tag}", "--layer", "own", "--only", "notes", "--yes"
    )
    print(a.stdout, b.stdout)
    assert a.returncode == b.returncode == 0, a.stdout + a.stderr + b.stdout + b.stderr
    assert counts_from(imp, f"files {tag}", f"notes {tag}") == facts.expected
    assert tree(src) == before  # the folder is only read


@pytest.mark.pc
def test_review_focus_2_names_survive_the_windows_share(imp: Stack, tmp_path: Path) -> None:
    src = tmp_path / "src"
    facts = make_corpus(src, notes=9, files=3, seed=2)
    name = f"names {uuid.uuid4().hex[:6]}"
    mounts = imp.run_import(src, "-c", "grep ' /source ' /proc/mounts", entrypoint="sh")
    fields = mounts.stdout.split()
    print(f"\n/source inside the import container: {mounts.stdout.strip()}")
    assert mounts.returncode == 0 and "ro" in fields[3].split(","), mounts.stdout
    done = imp.run_import(src, "run", "--name", name, "--layer", "own", "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    stored = entries(imp, name)
    assert set(stored) == set(facts.paths)  # every name exactly as the host has it
    for rel, ns in stored.items():
        host = (src / rel).stat().st_mtime_ns
        assert ns // 10**9 == host // 10**9, (rel, ns, host)
    exact = sum(1 for rel, ns in stored.items() if ns == (src / rel).stat().st_mtime_ns)
    print(f"modified times carried to the nanosecond: {exact} of {len(stored)}")


def test_source_shared_writable_is_refused(imp: Stack, tmp_path: Path) -> None:
    src = tmp_path / "src"
    make_corpus(src, notes=3, files=1, seed=3)
    before, reports = tree(src), sorted(os.listdir(reports_dir(imp)))
    known = batches(imp)
    done = imp.run_import(
        src, "run", "--name", "writable", "--layer", "own", "--yes", read_only=False
    )
    assert done.returncode == 2, done.stdout + done.stderr
    assert "read-only" in done.stderr
    assert batches(imp) == known
    assert tree(src) == before and sorted(os.listdir(reports_dir(imp))) == reports


@pytest.mark.pc
def test_report_lands_in_the_install_folder(imp: Stack, tmp_path: Path) -> None:
    src = tmp_path / "src"
    facts = make_corpus(src, notes=5, files=2, seed=4)
    name = f"report {uuid.uuid4().hex[:6]}"
    before = set(os.listdir(reports_dir(imp)))
    done = imp.run_import(src, "run", "--name", name, "--layer", "own", "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    (new,) = set(os.listdir(reports_dir(imp))) - before
    # Where the owner's computer has it, not the container's /reports.
    assert f"The report is at {reports_dir(imp) / new}." in done.stdout
    assert "/reports/" not in done.stdout
    text = (reports_dir(imp) / new).read_bytes().decode("utf-8")
    lines = text.splitlines()
    assert lines[0] == f"# Import: {name}"
    first = next(i for i, ln in enumerate(lines) if ln.startswith("Found "))
    assert first < 8 and lines[first].startswith(f"Found {facts.files} files:")
    assert lines[first].endswith("Every file is accounted for.")


def test_import_cannot_see_the_locked_store(imp: Stack, tmp_path: Path) -> None:
    # The image has an empty folder for every store, so the proof is the store's own files
    # (pre-flight F16), as for the worker in test_stack.py.
    src = tmp_path / "src"
    src.mkdir()
    for path, present in (
        ("/data/holdings/holdings.db", True),
        ("/data/locked/locked.db", False),
        ("/data/locked/artifacts-locked", False),
    ):
        done = imp.run_import(src, "-c", f"ls {path}", entrypoint="sh")
        assert (done.returncode == 0) is present, (path, done.stdout, done.stderr)


@pytest.mark.pc
def test_f26_a_fresh_install_gets_its_report_folder(imp: Stack, tmp_path: Path) -> None:
    # No import-reports folder yet, as on a fresh install: Compose makes it (create_host_path
    # defaults to true), and on Docker Desktop uid 10001 can write into it.
    src = tmp_path / "src"
    make_corpus(src, notes=2, files=1, seed=5)
    missing = tmp_path / "fresh install" / "import-reports"
    fresh = replace(imp, env={**imp.env, "CLEAR_IMPORT_REPORTS": str(missing)})
    done = fresh.run_import(src, "run", "--name", "fresh", "--layer", "own", "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    (report,) = missing.iterdir()
    assert report.read_bytes().decode("utf-8").startswith("# Import: fresh")
    assert f"The report is at {report}." in done.stdout


# --- under load on this PC (Task 8) ----------------------------------------------------------
#
# The first test of two writers on the real schema: the import and the api both write the
# holdings while tests/stack/load.py captures without pause. Each test gets a whole stack of
# its own (pre-flight F23), torn down with `down -v`. Run them one at a time:
#
#     .venv/Scripts/python -m pytest tests/stack/test_import_stack.py -m pc -s -k fr_14_11
#     .venv/Scripts/python -m pytest tests/stack/test_import_stack.py -m pc -s -k fr_14_7

LOAD_NOTES, LOAD_FILES = 2000, 300  # about 500 MB, made on the host disk
# The kill runs use a smaller folder: 500 MB through the share made Docker's VM borrow about
# 0.9 GB of host memory, more than this PC had spare (controller's rulings, Task 8). Still over
# 1,000 files, so a kill at 30 to 70 % of them lands well inside the copy.
KILL_NOTES, KILL_FILES = 1000, 30  # about 50 MB
# The kill is timed by the copy's progress, not by the clock: once a random 30 to 70 % of the
# files are in. In the backup run, backup-now starts about 15 % of the files earlier, so it
# is reading when the kill lands.
KILL_AT = (0.3, 0.7)
BACKUP_LEAD = 0.15
WARM_UP_S = 5
AFTER_IMPORT_S = 30
MEMORY_WAIT_S = 900
KILL_RUNS = 3
BACKUP_RUN = 3  # the run whose kill lands while a backup-now is running
LOCK_NEEDLES = ("database is locked", "SQLITE_BUSY")
IMPORT_TIMEOUT_S = 3600
STALE_SECONDS = 60  # clear.imports.batch.STALE_SECONDS: a beat this old is interrupted

_ESTIMATE = """
import json
from pathlib import Path
from clear.config import load_config
from clear.imports.estimate import PER_FILE_SECONDS, estimate
e = estimate(load_config(), Path('/source'))
files = sum(n for n, _ in e.by_kind.values())
read_s = e.seconds - files * PER_FILE_SECONDS
print(json.dumps({
    "files": files, "bytes_new": e.bytes_new, "seconds": e.seconds,
    "per_file_seconds": PER_FILE_SECONDS,
    "read_rate": e.bytes_new / read_s if read_s > 0 else None,
}))
"""

_BATCH_DETAIL = """
import json, sqlite3, sys
c = sqlite3.connect('file:/data/holdings/holdings.db?mode=ro', uri=True)
row = c.execute(
    "SELECT b.id, b.status, b.started_at, b.finished_at, "
    "(SELECT count(*) FROM import_entry e WHERE e.batch_id = b.id AND e.outcome = 'imported'), "
    "(SELECT count(*) FROM item i WHERE i.import_batch_id = b.id) "
    "FROM import_batch b WHERE b.name = ?", (sys.argv[1],)
).fetchone()
print(json.dumps(row))
"""

# Inside the api container, read-only: one line `[status, files in]` about every 0.2 s for the
# batch named argv[1], until argv[2] files are in, the batch leaves 'running', or 10 minutes
# pass. It exits on its own, so nothing is left running in the container.
_PROGRESS = """
import json, sqlite3, sys, time
name, target = sys.argv[1], int(sys.argv[2])
c = sqlite3.connect('file:/data/holdings/holdings.db?mode=ro', uri=True)
deadline = time.monotonic() + 600
while time.monotonic() < deadline:
    row = c.execute(
        "SELECT b.status, (SELECT count(*) FROM import_entry e WHERE e.batch_id = b.id "
        "AND e.outcome = 'imported') FROM import_batch b WHERE b.name = ?", (name,)
    ).fetchone()
    print(json.dumps(row), flush=True)
    if row is not None and (row[0] != 'running' or row[1] >= target):
        break
    time.sleep(0.2)
"""

# Runs in a one-off container of the engine image; opens the holdings read-only.
_STRAYS = """
import json, time
from pathlib import Path
from clear.artifacts import ArtifactStore
from clear.db import open_db
from clear.items import SWEEP_AGE
root = Path('/data/holdings/artifacts')
conn = open_db(Path('/data/holdings/holdings.db'), readonly=True)
refs = {r[0] for r in conn.execute('SELECT artifact_digest FROM original')}
store = ArtifactStore(root, readonly=True)
now = time.time()
stray = [now - store.path(d).stat().st_mtime for d in store.digests() if d not in refs]
tmp = [now - p.stat().st_mtime for p in (root / 'tmp').iterdir() if p.is_file()]
print(json.dumps({"stray_ages_s": stray, "tmp_ages_s": tmp,
                  "sweep_age_s": SWEEP_AGE.total_seconds()}))
"""


def wait_for_memory(what: str) -> float:
    """Wait for MIN_FREE_BYTES of host memory (never less); skip after MEMORY_WAIT_S."""
    deadline = time.monotonic() + MEMORY_WAIT_S
    while True:
        free = free_host_memory()
        if free is None or free >= MIN_FREE_BYTES:
            shown = "unknown" if free is None else f"{free / 2**30:.2f} GiB"
            print(f"\n[memory before {what}] host free: {shown}", flush=True)
            return -1.0 if free is None else free / 2**30
        if time.monotonic() > deadline:
            pytest.skip(
                f"only {free / 2**30:.2f} GiB of host memory stayed free for "
                f"{MEMORY_WAIT_S} s; {what} needs 1.5 GiB, so it was not started"
            )
        time.sleep(10)


@dataclass
class Corpus:
    src: Path
    facts: CorpusFacts
    seed: int
    size: int
    run: int  # which kill run, 0 for the load test


@pytest.fixture
def corpus(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Corpus]:
    """The made-up folder, written to the host disk before the stack starts, so the memory
    Windows spends writing it is back before anything heavy runs. Deleted afterwards: pytest
    keeps its last temporary folders, and these are hundreds of MB."""
    run = getattr(request, "param", 0)
    seed = (seed_from_env() + run) % 2**32
    src = tmp_path / "src"
    notes, files = (KILL_NOTES, KILL_FILES) if run else (LOAD_NOTES, LOAD_FILES)
    facts = make_corpus(src, notes=notes, files=files, seed=seed)
    size = corpus_bytes(src, facts)
    print(f"corpus: {facts.files} files, {size / 2**20:.0f} MB, seed {seed}", flush=True)
    yield Corpus(src, facts, seed, size, run)
    shutil.rmtree(src, ignore_errors=True)


@pytest.fixture
def busy(built: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    """A whole throwaway stack of its own, signed in; `down -v` afterwards."""
    wait_for_memory("the stack")
    s = make_project(tmp_path_factory.mktemp("busy-stack"))
    try:
        bring_up(s)
        yield s
    finally:
        s.down()


def import_containers(stack: Stack) -> list[str]:
    out = docker(
        "ps", "-q",
        "--filter", f"label=com.docker.compose.project={stack.name}",
        "--filter", "label=com.docker.compose.service=import",
    ).stdout  # fmt: skip
    return out.split()


@dataclass
class ImportRun:
    """`import run` through the one-shot service, in the background, its output collected."""

    proc: subprocess.Popen[str]
    lines: list[str] = field(default_factory=list)
    estimated_at: float | None = None  # when the estimate was printed: copying starts next
    began: float = field(default_factory=time.time)
    ended: float | None = None
    reader: threading.Thread | None = None

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.append(line)
            if self.estimated_at is None and line.strip().startswith("Time:"):
                self.estimated_at = time.monotonic()

    def wait(self, timeout: float = IMPORT_TIMEOUT_S) -> int:
        self.proc.wait(timeout=timeout)
        self.ended = time.time()
        if self.reader is not None:
            self.reader.join(timeout=60)
        return self.proc.returncode

    @property
    def output(self) -> str:
        return "".join(self.lines)


def start_import(stack: Stack, src: Path, name: str) -> ImportRun:
    compose = ["docker", "compose", "-p", stack.name, *stack.files, "--profile", "import"]
    share = ["-v", f"{src}:/source:ro"]
    args = ["run", "--name", name, "--layer", "own", "--yes"]
    run = ImportRun(
        proc=subprocess.Popen(  # noqa: S603
            [*compose, "run", "--rm", "-T", *share, "import", *args],
            cwd=ROOT,
            env=stack.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    )
    run.reader = threading.Thread(target=run._read, daemon=True)
    run.reader.start()
    return run


class Watch:
    """docker stats and host memory about every second, in a thread. Below the run floor it
    stops the load and the import, and the test fails: not a result, the PC was about to swap."""

    def __init__(self, stack: Stack, load: Load) -> None:
        self.stack, self.load = stack, load
        self.peaks: dict[str, float] = {}
        self.lowest_free = math.inf
        self.tripped: str | None = None
        self._n = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            sample_memory(self.stack, self.peaks)
            free = free_host_memory()
            self._n += 1
            if self._n % 10 == 1:
                shown = "unknown" if free is None else f"{free / 2**20:.0f} MB"
                print(
                    f"[watch] host free {shown}; peaks MB "
                    f"{ {k: round(v / 2**20) for k, v in self.peaks.items()} }",
                    flush=True,
                )
            if free is not None:
                self.lowest_free = min(self.lowest_free, free)
                if free < MIN_FREE_DURING_RUN:
                    self.tripped = f"only {free / 2**20:.0f} MB of host memory left"
                    for cid in import_containers(self.stack):
                        docker("kill", cid)
                    self.load.kill()
                    return
            self._stop.wait(1.0)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=30)
        if self.tripped:
            pytest.fail(f"stopped: {self.tripped}. Not a result; the PC was about to swap.")

    def peak_mb(self, prefix: str) -> float:
        return round(max((v for k, v in self.peaks.items() if k.startswith(prefix)), default=0)
                     / 2**20, 1)  # fmt: skip


def predicted(stack: Stack, src: Path) -> dict[str, Any]:
    done = stack.run_import(src, "-c", _ESTIMATE, entrypoint="python")
    assert done.returncode == 0, done.stdout + done.stderr
    result: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return result


def batch_detail(stack: Stack, name: str) -> dict[str, Any]:
    done = stack.compose("exec", "-T", "api", "python", "-c", _BATCH_DETAIL, name)
    assert done.returncode == 0, done.stderr
    row = json.loads(done.stdout)
    assert row, f"no batch named {name}"
    keys = ("id", "status", "started_at", "finished_at", "entries_imported", "items")
    return dict(zip(keys, row, strict=True))


def one_off(stack: Stack, script: str) -> dict[str, Any]:
    done = stack.compose(
        "run", "--rm", "--no-deps", "-T", "--entrypoint", "python", "api", "-c", script
    )
    assert done.returncode == 0, done.stdout + done.stderr
    result: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return result


def all_items(stack: Stack) -> list[dict[str, Any]]:
    c = stack.client()
    items: list[dict[str, Any]] = []
    before: str | None = None
    while True:
        params: dict[str, str | int] = {"limit": 100}
        if before:
            params["before"] = before
        r = c.get("/v1/items", params=params)
        assert r.status_code == 200, r.text
        page = r.json()
        items += page["items"]
        before = page["next_before"]
        if not before:
            return items


def interrupted_import(stack: Stack) -> str | None:
    r = stack.client().get("/v1/status")
    assert r.status_code == 200, r.text
    value: str | None = r.json()["interrupted_import"]
    return value


def check_acknowledged(stack: Stack, load: Load) -> tuple[int, list[str], list[str]]:
    """(acknowledged, missing, with other bytes): every capture the load was answered for."""
    acked = load.acknowledged()
    c = stack.client()
    missing: list[str] = []
    wrong: list[str] = []
    for item_id, digest, layer, kind, ccid, _status, _attempts in acked:
        r = c.get(f"/v1/items/{item_id}")
        if r.status_code != 200:
            missing.append(f"{item_id} ({ccid}): {r.status_code}")
            continue
        body = r.json()
        if kind == "text":
            got = hashlib.sha256((body["text"] or "").encode("utf-8")).hexdigest()
        else:
            original = c.get(f"/v1/items/{item_id}/original")
            got = hashlib.sha256(original.content).hexdigest() if original.is_success else "-"
        if got != digest or body["layer"] != layer or body["client_capture_id"] != ccid:
            wrong.append(f"{item_id} ({ccid})")
    return len(acked), missing, wrong


def capture_times(load: Load, start: float, end: float) -> dict[str, list[float]]:
    """Seconds to each 201 for captures sent between `start` and `end` (Unix time)."""
    times: dict[str, list[float]] = {"text": [], "file": []}
    for line in load.times.read_text(encoding="utf-8").splitlines():
        kind, status, seconds, sent = line.split("\t")
        if status == "201" and start <= float(sent) <= end:
            times[kind].append(float(seconds))
    return times


def latency(values: list[float]) -> dict[str, float | int]:
    ordered = sorted(values)
    if not ordered:
        return {"n": 0}
    return {
        "n": len(ordered),
        "p50_s": round(ordered[len(ordered) // 2], 3),
        "p95_s": round(p95(ordered), 3),
        "max_s": round(ordered[-1], 3),
    }


def lock_messages(stack: Stack, *outputs: str) -> dict[str, int]:
    found = {
        s: sum(count_in_logs(stack, s, n) for n in LOCK_NEEDLES)
        for s in ("api", "worker", "backup")
    }
    found["import"] = sum(o.count(n) for o in outputs for n in LOCK_NEEDLES)
    return found


def import_mem_limit(peak_mb: float) -> int:
    """Twice the peak, rounded up to the next 32 MB, never below 64 MB. In MB (Task 8)."""
    return max(64, math.ceil(2 * peak_mb / 32) * 32)


def compose_import_limit_mb(stack: Stack) -> float:
    done = stack.compose("--profile", "import", "config", "--format", "json")
    assert done.returncode == 0, done.stderr
    return int(json.loads(done.stdout)["services"]["import"]["mem_limit"]) / 2**20


def corpus_bytes(src: Path, facts: CorpusFacts) -> int:
    return sum((src / rel).stat().st_size for rel in facts.paths)


def write_summary(folder: Path, summary: dict[str, Any]) -> None:
    text = json.dumps(summary, indent=2, default=str)
    (folder / "summary.json").write_text(text, encoding="utf-8")
    print(text, flush=True)


@pytest.mark.pc
def test_fr_14_11_capture_unblocked_while_importing(
    corpus: Corpus, busy: Stack, tmp_path: Path
) -> None:
    seed, src, facts, size = corpus.seed, corpus.src, corpus.facts, corpus.size
    guess = predicted(busy, src)
    evidence = tmp_path / "load"
    evidence.mkdir()
    name = f"load {uuid.uuid4().hex[:6]}"
    print(f"evidence folder: {tmp_path}; {facts.files} files, {size / 2**20:.0f} MB", flush=True)
    free_before = wait_for_memory("the import")
    load = start_load(busy, evidence, seed)
    watch = Watch(busy, load)
    imp: ImportRun | None = None
    try:
        pause(WARM_UP_S, load)
        imp = start_import(busy, src, name)
        code = imp.wait()
        assert imp.ended is not None
        pause(AFTER_IMPORT_S, load)
        assert load.proc.poll() is None, "the load stopped on its own"
        load.stop()
    finally:
        watch.stop()
        load.kill()
        if imp is not None and imp.proc.poll() is None:
            imp.proc.kill()
    print(imp.output)
    actual = imp.ended - imp.began
    during = capture_times(load, imp.began, imp.ended)
    after = capture_times(load, imp.ended, math.inf)
    row = batches(busy)[name]
    detail = batch_detail(busy, name)
    acked, missing, wrong = check_acknowledged(busy, load)
    checked = check_stores(busy, "api", load.prefix, STORES)
    checked |= check_stores(busy, "worker", load.prefix, ("index",))
    locks = lock_messages(busy, imp.output)
    final_backup = busy.clear("backup", "backup-now")
    final_drill = busy.clear("backup", "restore-drill")
    rate = guess["read_rate"]
    per_file = None if not rate else (actual - guess["bytes_new"] / rate) / facts.files
    import_peak = watch.peak_mb("import")
    summary: dict[str, Any] = {
        "seed": seed,
        "host_free_gib_before": round(free_before, 2),
        "lowest_host_free_mb": round(watch.lowest_free / 2**20),
        "corpus": {"files": facts.files, "notes": facts.notes, "bytes": size},
        "import_exit": code,
        "batch": row,
        "batch_times": detail,
        "actual_s": round(actual, 1),
        "estimate": guess,
        "files_per_s": round(facts.files / actual, 1),
        "mb_per_s": round(size / 2**20 / actual, 1),
        "share_read_mb_per_s": None if not rate else round(rate / 2**20, 1),
        "per_file_overhead_s": None if per_file is None else round(per_file, 4),
        "capture_during_import": {k: latency(v) for k, v in during.items()},
        "capture_after_import": {k: latency(v) for k, v in after.items()},
        "acknowledged": acked,
        "missing": missing,
        "wrong_bytes": wrong,
        "lock_messages": locks,
        "stores": checked,
        "peak_mb": {"import": import_peak, "api": watch.peak_mb("api")},
        "import_mem_limit_mb": compose_import_limit_mb(busy),
        "import_mem_limit_proposed_mb": import_mem_limit(import_peak),
        "final_backup": (final_backup.returncode, final_backup.stdout.strip()),
        "final_drill": (final_drill.returncode, final_drill.stdout.strip()),
    }
    write_summary(tmp_path, summary)

    assert code == 0, imp.output
    assert {
        "files": row["found"], "imported": row["imported"], "skipped": row["skipped"],
        "failed": row["failed"],
    } == {
        "files": facts.files, "imported": facts.notes + facts.others, "skipped": facts.empty,
        "failed": 0,
    }  # fmt: skip
    assert row["status"] == "complete"
    assert during["text"] and during["file"], "no capture was answered while the import ran"
    assert p95(during["text"]) < NFR_1_1_P95_S, summary["capture_during_import"]
    assert p95(during["file"]) < NFR_1_1_P95_S, summary["capture_during_import"]
    assert not missing, missing
    assert not wrong, wrong
    assert not any(locks.values()), locks
    for store in (*STORES, "index"):
        assert checked[store]["integrity"] == ["ok"], (store, checked[store])
    assert checked["audit"]["verify"] is None
    assert final_backup.returncode == 0, final_backup.stdout + final_backup.stderr
    assert final_drill.returncode == 0, final_drill.stdout + final_drill.stderr


@pytest.mark.pc
@pytest.mark.parametrize("corpus", range(1, KILL_RUNS + 1), indirect=True)
def test_fr_14_7_killed_import_leaves_nothing(corpus: Corpus, busy: Stack, tmp_path: Path) -> None:
    run = corpus.run
    seed, src, facts = corpus.seed, corpus.src, corpus.facts
    rng = random.Random(seed)  # noqa: S311 - test schedule, not security
    during_backup = run == BACKUP_RUN
    total = facts.notes + facts.others
    target = round(rng.uniform(*KILL_AT) * total)
    backup_from = max(1, target - round(BACKUP_LEAD * total))
    tag = uuid.uuid4().hex[:6]
    killed_name, again_name = f"killed {tag}", f"again {tag}"
    evidence = tmp_path / "load"
    evidence.mkdir()
    print(
        f"run {run}, seed {seed}: kill once {target} of {total} files are in"
        f"{' during a backup-now' if during_backup else ''}; evidence folder: {tmp_path}",
        flush=True,
    )
    free_before = wait_for_memory("the import")
    load = start_load(busy, evidence, seed)
    watch = Watch(busy, load)
    first: ImportRun | None = None
    second: ImportRun | None = None
    backup: dict[str, Any] = {}
    worker: threading.Thread | None = None
    backup_running_at_kill: bool | None = None
    progress: list[list[Any] | None] = []
    try:
        pause(WARM_UP_S, load)
        first = start_import(busy, src, killed_name)
        watcher = subprocess.Popen(  # noqa: S603
            [  # noqa: S607
                "docker",
                "compose",
                "-p",
                busy.name,
                *busy.files,
                "exec",
                "-T",
                "api",
                "python",
                "-c",
                _PROGRESS,
                killed_name,
                str(target),
            ],  # fmt: skip
            cwd=ROOT,
            env=busy.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        assert watcher.stdout is not None
        for line in watcher.stdout:
            row = json.loads(line)
            progress.append(row)
            if row is None:
                continue
            if during_backup and worker is None and row[1] >= backup_from:
                # Started before the kill, so the backup is reading when the kill lands.
                worker = threading.Thread(target=run_backup, args=(busy, backup))
                worker.start()
            if row[0] != "running" or row[1] >= target:
                break
        watcher.wait(timeout=60)
        last = progress[-1] if progress else None
        assert last is not None and last[0] == "running" and last[1] >= target, (
            f"the copy never reached {target} files while running: {last}\n" + first.output
        )
        assert first.proc.poll() is None, "the import ended before the kill:\n" + first.output
        if worker is not None:
            backup_running_at_kill = worker.is_alive()
        (cid,) = import_containers(busy)
        assert docker("kill", cid).returncode == 0
        killed_at = time.monotonic()
        first_code = first.wait(timeout=120)
        killed = batch_detail(busy, killed_name)
        visible = all_items(busy)
        imported_visible = [i["id"] for i in visible if i["origin"] == "import"]
        status_right_after = interrupted_import(busy)
        deadline = time.monotonic() + STALE_SECONDS + 60
        while (shown := interrupted_import(busy)) is None and time.monotonic() < deadline:
            pause(2, load)
        shown_after_s = round(time.monotonic() - killed_at, 1)
        if worker is not None:
            worker.join(timeout=900)
        second = start_import(busy, src, again_name)
        second_code = second.wait()
        pause(WARM_UP_S, load)
        assert load.proc.poll() is None, "the load stopped on its own"
        load.stop()
    finally:
        watch.stop()
        load.kill()
        for r in (first, second):
            if r is not None and r.proc.poll() is None:
                r.proc.kill()
        if worker is not None:
            worker.join(timeout=900)
    assert second is not None and second.ended is not None
    print(first.output, second.output)
    reverted = batch_detail(busy, killed_name)
    again = batch_detail(busy, again_name)
    again_row = batches(busy)[again_name]
    status_after = interrupted_import(busy)
    strays = one_off(busy, _STRAYS)
    acked, missing, wrong = check_acknowledged(busy, load)
    checked = check_stores(busy, "api", load.prefix, STORES)
    locks = lock_messages(busy, first.output, second.output)
    b = backup.get("done")
    summary: dict[str, Any] = {
        "run": run,
        "seed": seed,
        "host_free_gib_before": round(free_before, 2),
        "lowest_host_free_mb": round(watch.lowest_free / 2**20),
        "files_to_import": total,
        "kill_target": target,
        "backup_from": backup_from if during_backup else None,
        "progress_polls": len(progress),
        "last_poll_before_kill": progress[-1] if progress else None,
        "corpus": {"files": facts.files, "bytes": corpus.size},
        "first_exit": first_code,
        "at_kill": killed,
        "imported_items_visible_after_kill": len(imported_visible),
        "interrupted_import_right_after_kill": status_right_after,
        "interrupted_import_shown": shown,
        "interrupted_import_shown_after_s": shown_after_s,
        "during_backup": during_backup,
        "backup_running_at_kill": backup_running_at_kill,
        "backup": None if b is None else (b.returncode, (b.stdout + b.stderr).strip()),
        "backup_error": backup.get("error"),
        "second_exit": second_code,
        "second_s": round(second.ended - second.began, 1),
        "reverted": reverted,
        "again": again,
        "again_counts": again_row,
        "interrupted_import_after": status_after,
        "strays": {
            "artifacts": len(strays["stray_ages_s"]),
            "tmp": len(strays["tmp_ages_s"]),
            "oldest_s": round(max(strays["stray_ages_s"] + strays["tmp_ages_s"], default=0), 1),
        },
        "acknowledged": acked,
        "missing": missing,
        "wrong_bytes": wrong,
        "lock_messages": locks,
        "stores": checked,
        "peak_mb": {"import": watch.peak_mb("import"), "api": watch.peak_mb("api")},
    }
    write_summary(tmp_path, summary)

    assert first_code == 137, first.output
    # Killed while copying: still running, with some files in and some not.
    assert killed["status"] == "running", killed
    assert 0 < killed["entries_imported"] < total, killed
    assert not imported_visible, f"imported items showed after the kill: {imported_visible[:5]}"
    assert shown == killed["id"], f"status never showed the interrupted import: {shown}"
    if during_backup:
        # The backup's own exit is not asserted (pre-flight F22): a backup taken while a
        # batch is pending may be marked damaged once that batch is reverted.
        assert backup_running_at_kill, "the backup ended before the kill"
        assert "error" not in backup, backup["error"]
    assert second_code == 0, second.output
    assert reverted["status"] == "reverted" and reverted["items"] == 0, reverted
    assert reverted["finished_at"] <= again["started_at"], (reverted, again)
    assert again["status"] == "complete"
    assert (again_row["found"], again_row["imported"], again_row["skipped"]) == (
        facts.files, facts.notes + facts.others, facts.empty,
    )  # fmt: skip
    assert again_row["failed"] == 0
    assert status_after is None
    # Every artifact file is referenced: the revert removed what the killed batch stored.
    assert not strays["stray_ages_s"], strays
    # A temporary file the kill cut short may stay until the sweep takes it, at SWEEP_AGE.
    assert all(a < strays["sweep_age_s"] for a in strays["tmp_ages_s"]), strays
    assert not missing, missing
    assert not wrong, wrong
    assert not any(locks.values()), locks
    for store in STORES:
        assert checked[store]["integrity"] == ["ok"], (store, checked[store])
    assert checked["audit"]["verify"] is None
