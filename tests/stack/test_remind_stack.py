"""The daily phone reminder in the running stack (Phase 5 Task 5), against two stubs.

The worker derives with the made-up OpenRouter (compose.stub.yaml) and sends to a made-up push
service (compose.push.yaml, tests/stack/push_stub.py), which plays one phone: it decrypts each
message with that phone's throwaway keys and records it. The push key is made by
`python -m clear push new-key` into a throwaway file, as an owner would make theirs. No real
push service, phone or key is involved, and every byte captured here is made up (FR-21.10).
"""

import json
import subprocess
import threading
import time
from collections.abc import Iterator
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
from tests.stack.test_interpret_stack import BASE_URL, STUB_KEY, STUB_OVERRIDE, STUB_SCRIPT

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


@pytest.fixture(scope="module")
def stack_with_stubs(built: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[PushStack]:
    require_memory()
    tmp = tmp_path_factory.mktemp("remind-stack")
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
        settings = {k: body[k] for k in ("points", "policy", "layers")} | {"cap_usd": 1.0}
        assert c.put("/v1/settings/interpretation", json=settings).status_code == 200
        _wait(s, lambda: c.get("/v1/push/key").json()["public_key"], "the worker's public key")
        _wait(s, lambda: (push_dir / "subscription.json").exists(), "the stub's subscription")
        yield PushStack(s, push_dir)
    finally:
        s.down()


def _minute_ahead() -> datetime:
    """Now plus a minute, moved past midnight first if the day would change meanwhile."""
    now = datetime.now(UTC)
    if now.hour == 23 and now.minute >= 55:
        time.sleep((60 - now.minute) * 60 - now.second + 5)
        now = datetime.now(UTC)
    return now + timedelta(minutes=1)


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
