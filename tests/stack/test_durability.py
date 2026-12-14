"""Proof under load on this PC (Task 13): kills, speed and memory.

Both tests drive tests/stack/load.py against the session stack and need a PC with room for
it, so both are marked `pc`. Run each in its own session, so each gets a fresh stack:

    .venv/Scripts/python -m pytest tests/stack/test_durability.py -m pc -s -k nfr_2_1
    .venv/Scripts/python -m pytest tests/stack/test_durability.py -m pc -s -k nfr_1_1

Every byte stored here is made up (FR-21.10).
"""

import hashlib
import json
import math
import os
import random
import re
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.stack.conftest import PASSPHRASE, Stack, docker, free_host_memory

LOAD = Path(__file__).with_name("load.py")
MIN_FREE_DURING_RUN = 700 * 1024 * 1024
ROUNDS = 10
BACKUP_ROUNDS = 2
STORES = ("holdings", "locked", "audit", "ops")  # the api's; index is checked in the worker
IDLE_S = 300
LOAD_S = 300
NFR_1_1_P95_S = 2.0
# A run this short could not have kept the load busy across ten kills: the runs here saw
# 3,300 to 5,700 captures.
MIN_ACKNOWLEDGED = 200


# --- the load ------------------------------------------------------------------------------


@dataclass
class Load:
    proc: subprocess.Popen[str]
    log: Path
    times: Path
    stop_file: Path
    prefix: str
    seed: int

    def stop(self, timeout: float = 420) -> None:
        self.stop_file.touch()
        out, err = self.proc.communicate(timeout=timeout)
        print(f"load: {out.strip()} {err.strip()}")
        assert self.proc.returncode == 0, f"the load failed: {out} {err}"

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.communicate()

    def acknowledged(self) -> list[list[str]]:
        lines = self.log.read_text(encoding="utf-8").splitlines()
        return [line.split("\t") for line in lines if line]


def start_load(stack: Stack, folder: Path, seed: int) -> Load:
    prefix = f"load-{uuid.uuid4().hex[:8]}"
    load = Load(
        proc=subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                str(LOAD),
                "--base",
                stack.base,
                "--log",
                str(folder / "acknowledged.tsv"),
                "--times",
                str(folder / "times.tsv"),
                "--stop",
                str(folder / "stop"),
                "--seed",
                str(seed),
                "--prefix",
                prefix,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        ),
        log=folder / "acknowledged.tsv",
        times=folder / "times.tsv",
        stop_file=folder / "stop",
        prefix=prefix,
        seed=seed,
    )
    assert load.proc.stdin is not None
    load.proc.stdin.write(PASSPHRASE + "\n")
    load.proc.stdin.close()
    return load


def seed_from_env() -> int:
    """CLEAR_TEST_SEED replays a run; otherwise a fresh seed, printed first."""
    seed = int(os.environ.get("CLEAR_TEST_SEED") or random.SystemRandom().randrange(2**32))
    print(f"\nseed: {seed}  (replay with CLEAR_TEST_SEED={seed})", flush=True)
    return seed


def guard_memory(load: Load) -> None:
    free = free_host_memory()
    if free is not None and free < MIN_FREE_DURING_RUN:
        load.kill()
        pytest.fail(
            f"stopped: only {free / 2**20:.0f} MB of host memory left (floor "
            f"{MIN_FREE_DURING_RUN / 2**20:.0f} MB). Not a durability result; the PC was "
            "about to swap."
        )


def pause(seconds: float, load: Load) -> None:
    """Sleep, checking host memory about once a second."""
    deadline = time.monotonic() + seconds
    while (left := deadline - time.monotonic()) > 0:
        guard_memory(load)
        time.sleep(min(1.0, left))


# --- checks inside the containers ----------------------------------------------------------

# Runs inside a one-off container of the engine image. Opens every database read-only.
CHECK_SCRIPT = """
import json, sys
from pathlib import Path
from clear.audit import AuditLog
from clear.db import open_db
prefix, names = sys.argv[1], sys.argv[2:]
out = {}
for name in names:
    conn = open_db(Path(f"/data/{name}/{name}.db"), readonly=True)
    row = {"integrity": [r[0] for r in conn.execute("PRAGMA integrity_check")]}
    if name in ("holdings", "locked"):
        row["items"] = tuple(conn.execute(
            "SELECT count(*), count(DISTINCT client_capture_id) FROM item "
            "WHERE client_capture_id LIKE ?", (prefix + "-%",)
        ).fetchone())
    if name == "audit":
        row["verify"] = AuditLog(conn, "check").verify()
    conn.close()
    out[name] = row
print(json.dumps(out))
"""


def run_backup(stack: Stack, into: dict[str, Any]) -> None:
    """`backup-now`, for a thread: the result or the error lands in `into`."""
    try:
        into["done"] = stack.clear("backup", "backup-now")
    except Exception as e:  # noqa: BLE001 - reported by the test, not swallowed
        into["error"] = repr(e)


def check_stores(stack: Stack, service: str, prefix: str, names: tuple[str, ...]) -> dict[str, Any]:
    done = stack.compose(
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--entrypoint",
        "python",
        service,
        "-c",
        CHECK_SCRIPT,
        prefix,
        *names,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    result: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return result


def api_container(stack: Stack) -> str:
    cid = stack.compose("ps", "-a", "-q", "api").stdout.strip()
    assert cid, "no api container"
    return cid


def kill_api(stack: Stack) -> int:
    """`docker kill` the api; returns its exit code once it has stopped."""
    cid = api_container(stack)
    killed = docker("kill", cid)
    assert killed.returncode == 0, killed.stderr
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        state = docker("inspect", "-f", "{{.State.Status}} {{.State.ExitCode}}", cid).stdout
        status, code = state.split()
        if status == "exited":
            return int(code)
        time.sleep(0.2)
    raise AssertionError("the api did not stop after docker kill")


def count_in_logs(stack: Stack, service: str, needle: str) -> int:
    done = stack.compose("logs", "--no-color", service)
    return (done.stdout + done.stderr).count(needle)


# --- NFR-2.1 -------------------------------------------------------------------------------


@pytest.mark.pc
def test_nfr_2_1_no_acknowledged_capture_is_lost(stack: Stack, tmp_path: Path) -> None:
    seed = seed_from_env()
    rng = random.Random(seed)  # noqa: S311 - test schedule, not security
    backup_rounds = set(rng.sample(range(3, ROUNDS + 1), BACKUP_ROUNDS))
    print(f"evidence folder: {tmp_path}; backup during rounds {sorted(backup_rounds)}")
    load = start_load(stack, tmp_path, seed)
    rounds: list[dict[str, Any]] = []
    backups: list[threading.Thread] = []
    try:
        for n in range(1, ROUNDS + 1):
            wait = rng.uniform(3, 14)
            backup: dict[str, Any] = {}
            if n in backup_rounds:
                lead = min(2.0, wait - 1)
                pause(wait - lead, load)
                # Started before the kill, so a long read is under way when the kill lands.
                worker = threading.Thread(target=run_backup, args=(stack, backup))
                worker.start()
                backups.append(worker)
                pause(lead, load)
                backup_running_at_kill = worker.is_alive()
            else:
                pause(wait, load)
            assert load.proc.poll() is None, "the load stopped on its own"
            guard_memory(load)
            code = kill_api(stack)
            killed_at = time.monotonic()
            assert code == 137, f"round {n}: the api exited with {code}, not 137"
            started = stack.compose("start", "api")
            assert started.returncode == 0, started.stderr
            stack.wait_healthy()
            back_after = time.monotonic() - killed_at
            row: dict[str, Any] = {
                "round": n,
                "wait_s": round(wait, 1),
                "back_after_s": round(back_after, 1),
            }
            row["exit"] = code
            if n in backup_rounds:
                worker.join(timeout=600)
                assert "error" not in backup, f"round {n}: backup-now raised {backup['error']}"
                b = backup["done"]
                row["backup_running_at_kill"] = backup_running_at_kill
                row["backup_exit"] = b.returncode
                row["backup_output"] = (b.stdout + b.stderr).strip()
            rounds.append(row)
            print(json.dumps(row), flush=True)
            if n in backup_rounds:
                assert backup_running_at_kill, f"round {n}: the backup ended before the kill"
                assert row["backup_exit"] == 0, f"round {n}: {row['backup_output']}"
        pause(3, load)  # a little load after the last restart, too
        load.stop()
    finally:
        load.kill()
        for t in backups:
            t.join(timeout=600)

    # Every acknowledged capture is there, with the bytes that were sent.
    acked = load.acknowledged()
    ccids = [a[4] for a in acked]
    assert len(ccids) == len(set(ccids)), "a capture was acknowledged twice in the log"
    resends = sum(int(a[6]) - 1 for a in acked)
    answered_200 = sum(1 for a in acked if a[5] == "200")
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

    checked = check_stores(stack, "api", load.prefix, STORES)
    checked |= check_stores(stack, "worker", load.prefix, ("index",))
    stored = checked["holdings"]["items"][0] + checked["locked"]["items"][0]
    distinct = checked["holdings"]["items"][1] + checked["locked"]["items"][1]
    locked_msgs = {
        s: count_in_logs(stack, s, "database is locked") for s in ("api", "worker", "backup")
    }
    final_backup = stack.clear("backup", "backup-now")
    final_drill = stack.clear("backup", "restore-drill")

    summary: dict[str, Any] = {
        "seed": seed,
        "rounds": len(rounds),
        "backup_rounds": sorted(backup_rounds),
        "captures_acknowledged": len(acked),
        "text": sum(1 for a in acked if a[3] == "text"),
        "files": sum(1 for a in acked if a[3] == "file"),
        "locked": sum(1 for a in acked if a[2] == "locked"),
        "resends": resends,
        "acknowledged_by_200": answered_200,
        "items_stored": stored,
        "missing": missing,
        "wrong_bytes": wrong,
        "database_is_locked": locked_msgs,
        "stores": checked,
        "final_backup": (final_backup.returncode, final_backup.stdout.strip()),
        "final_drill": (final_drill.returncode, final_drill.stdout.strip()),
        "round_detail": rounds,
    }
    (tmp_path / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))

    # The run really happened: enough load, every kill landed, and kills hit work in flight.
    assert len(rounds) == ROUNDS
    assert all(r["exit"] == 137 for r in rounds)
    assert len(acked) >= MIN_ACKNOWLEDGED, f"only {len(acked)} captures were acknowledged"
    assert resends > 0, "no capture had to be sent again: no kill landed on a request"
    assert not missing, f"acknowledged captures missing: {missing}"
    assert not wrong, f"acknowledged captures with other bytes: {wrong}"
    assert stored == distinct == len(set(ccids)), "a re-send made a duplicate, or one is lost"
    for name in (*STORES, "index"):
        assert checked[name]["integrity"] == ["ok"], (name, checked[name])
    assert checked["audit"]["verify"] is None
    assert final_backup.returncode == 0, final_backup.stdout + final_backup.stderr
    assert final_drill.returncode == 0, final_drill.stdout + final_drill.stderr


# --- NFR-1.1 and memory ----------------------------------------------------------------------

UNITS = {"B": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "kB": 1e3, "MB": 1e6, "GB": 1e9}


def to_bytes(text: str) -> float:
    m = re.fullmatch(r"([\d.]+)\s*([A-Za-z]+)", text.strip())
    assert m, text
    return float(m.group(1)) * UNITS[m.group(2)]


def sample_memory(stack: Stack, peaks: dict[str, float]) -> None:
    out = docker("stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}").stdout
    for line in out.splitlines():
        name, _, usage = line.partition("\t")
        if not name.startswith(stack.name + "-"):
            continue
        service = name.removeprefix(stack.name + "-").rsplit("-", 1)[0]
        used = to_bytes(usage.split("/")[0])
        peaks[service] = max(peaks.get(service, 0.0), used)


def watch(stack: Stack, seconds: float, load: Load | None) -> dict[str, float]:
    peaks: dict[str, float] = {}
    lowest_free = math.inf
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        sample_memory(stack, peaks)
        free = free_host_memory()
        if free is not None:
            lowest_free = min(lowest_free, free)
            if free < MIN_FREE_DURING_RUN:
                if load is not None:
                    load.kill()
                pytest.fail(f"stopped: only {free / 2**20:.0f} MB of host memory left")
        if load is not None:
            assert load.proc.poll() is None, "the load stopped on its own"
        time.sleep(1)
    peaks["_lowest_host_free"] = lowest_free
    return peaks


def p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def mem_limit(peak: float) -> int:
    """Twice the peak, rounded up to the next 32 MB, never below 48 MB. In MB."""
    return max(48, math.ceil(2 * peak / 2**20 / 32) * 32)


@pytest.mark.pc
def test_nfr_1_1_capture_answers_within_two_seconds(stack: Stack, tmp_path: Path) -> None:
    seed = seed_from_env()
    print(f"evidence folder: {tmp_path}; idle {IDLE_S}s, then load {LOAD_S}s", flush=True)
    idle = watch(stack, IDLE_S, None)
    load = start_load(stack, tmp_path, seed)
    try:
        busy = watch(stack, LOAD_S, load)
        load.stop()
    finally:
        load.kill()
    times: dict[str, list[float]] = {"text": [], "file": []}
    for line in load.times.read_text(encoding="utf-8").splitlines():
        kind, status, seconds = line.split("\t")[:3]
        if status == "201":
            times[kind].append(float(seconds))
    services = sorted(k for k in {*idle, *busy} if not k.startswith("_"))
    peaks = {s: max(idle.get(s, 0.0), busy.get(s, 0.0)) for s in services}
    summary: dict[str, Any] = {
        "seed": seed,
        "captures": {k: len(v) for k, v in times.items()},
        "p95_s": {k: round(p95(v), 3) for k, v in times.items()},
        "median_s": {k: round(sorted(v)[len(v) // 2], 3) for k, v in times.items()},
        "idle_peak_mb": {s: round(idle.get(s, 0.0) / 2**20, 1) for s in services},
        "load_peak_mb": {s: round(busy.get(s, 0.0) / 2**20, 1) for s in services},
        "mem_limit_mb": {s: mem_limit(peaks[s]) for s in services},
        "lowest_host_free_mb": round(
            min(idle["_lowest_host_free"], busy["_lowest_host_free"]) / 2**20
        ),
        "database_is_locked": count_in_logs(stack, "api", "database is locked"),
    }
    (tmp_path / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    assert times["text"] and times["file"]
    assert summary["p95_s"]["text"] < NFR_1_1_P95_S
    assert summary["p95_s"]["file"] < NFR_1_1_P95_S


# --- the largest upload the default settings allow --------------------------------------------

MIB = 1024 * 1024
DEFAULT_MAX_UPLOAD = 50 * MIB  # clear.example.toml [capture] max_upload_mb = 50: at the cap


def compose_mem_limit(stack: Stack, service: str) -> int:
    done = stack.compose("config", "--format", "json")
    assert done.returncode == 0, done.stderr
    return int(json.loads(done.stdout)["services"][service]["mem_limit"])


@pytest.mark.pc
def test_a_50_mb_upload_fits_the_api_memory_limit(stack: Stack) -> None:
    """The api limit came from files of at most 3 MB; the default cap is 50 MB."""
    limit = compose_mem_limit(stack, "api")
    data = os.urandom(DEFAULT_MAX_UPLOAD)  # made-up bytes
    digest = hashlib.sha256(data).hexdigest()
    ccid = f"big-{uuid.uuid4().hex[:8]}"
    peaks: dict[str, float] = {}
    sampling = threading.Event()

    def sample() -> None:
        while not sampling.is_set():
            sample_memory(stack, peaks)

    sampler = threading.Thread(target=sample)
    sampler.start()
    try:
        c = stack.client()
        c.timeout = httpx.Timeout(300)
        answers = []
        for _ in range(2):  # the capture, then its re-send
            answers.append(
                c.post(
                    "/v1/captures",
                    data={"client_capture_id": ccid},
                    files={"file": ("made-up.png", data, "image/png")},
                )
            )
        original = c.get(f"/v1/items/{answers[0].json()['id']}/original")
    finally:
        sampling.set()
        sampler.join()
    api_peak = peaks.get("api", 0.0)
    print(
        f"\n50 MB upload: answers {[a.status_code for a in answers]}; api peak "
        f"{api_peak / MIB:.1f} MB of its {limit / MIB:.0f} MB limit"
    )
    assert answers[0].status_code == 201, answers[0].text
    assert answers[1].status_code == 200, answers[1].text
    assert answers[1].json()["id"] == answers[0].json()["id"]
    assert original.status_code == 200
    assert hashlib.sha256(original.content).hexdigest() == digest
    assert 0 < api_peak < limit
