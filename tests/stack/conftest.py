"""Fixtures for the stack tests: they drive Docker Compose from the host.

Each running project is a throwaway: name `clear-test-<random>`, its own named volumes, a free
port on 127.0.0.1, a temporary backup folder with the marker file, a temporary clear.toml,
a throwaway age identity and two empty OpenRouter key files. `docker compose down -v` runs only on these throwaway projects.

The host needs only Python with pytest and httpx (tests/stack/requirements.txt) and `docker`.
"""

import ctypes
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = ROOT / "compose.yaml"
# The tag every stack test builds. Never a released version: a test build under a release tag
# would replace the real image for any `docker compose run` on this PC (run does not pull).
TEST_TAG = "0.0.0-test"
ENGINE_IMAGE = f"ghcr.io/hamadsec/clear-engine:{TEST_TAG}"
PASSPHRASE = "made-up stack test passphrase"  # noqa: S105 - made up, throwaway stack
MIN_FREE_BYTES = 1536 * 1024 * 1024
# Short cycles so heartbeats and the status page settle within seconds.
TEST_CONFIG = '[worker]\ncycle_seconds = 2\n\n[install]\ntimezone = "UTC"\n'


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "pc: needs a Docker Desktop PC (a Windows folder bind-mounted into Linux)"
    )


# CI sets CLEAR_STACK_NO_SKIPS=1: there a skipped stack test (say, the memory guard on a small
# runner) fails the run instead of passing it silently (Task 10 review M2). On this PC the
# guard's skip stays a skip.
NO_SKIPS = "CLEAR_STACK_NO_SKIPS"
_skipped: list[str] = []


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.skipped:
        _skipped.append(report.nodeid)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if os.environ.get(NO_SKIPS) == "1" and _skipped:
        heading = f"\n{NO_SKIPS}=1, and {len(_skipped)} stack test(s) were skipped:"
        print(heading, *_skipped, sep="\n")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def docker(
    *args: str,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    check: bool = False,
    timeout: float = 600,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        cwd=ROOT,
        env=env,
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
        timeout=timeout,
    )


def compose_env(**values: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLEAR_")}
    env["MSYS_NO_PATHCONV"] = "1"
    env["CLEAR_VERSION"] = TEST_TAG  # the tag the tests build, whatever a local .env says
    env.update(values)
    return env


@pytest.fixture(scope="session")
def cfg(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """`docker compose config` of the install package, with the restore and import profiles."""
    backup = tmp_path_factory.mktemp("cfg-backup")
    env = compose_env(CLEAR_BACKUP_DIR=str(backup), **no_keys(backup))
    done = docker(
        "compose",
        "-f",
        str(COMPOSE_FILE),
        "--profile",
        "restore",
        "--profile",
        "import",
        "config",
        "--format",
        "json",
        env=env,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


# --- memory --------------------------------------------------------------------------------


class _MemoryStatus(ctypes.Structure):
    _fields_ = [  # noqa: RUF012 - ctypes layout
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def free_host_memory() -> int | None:
    if sys.platform == "win32":
        status = _MemoryStatus()
        status.dwLength = ctypes.sizeof(_MemoryStatus)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
            return int(status.ullAvailPhys)
        return None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except OSError:
        return None
    return None


def report_memory(when: str) -> None:
    free = free_host_memory()
    stats = docker("stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}").stdout
    print(
        f"\n[memory {when}] host free: {'unknown' if free is None else f'{free / 2**30:.2f} GiB'}"
    )
    print(stats.rstrip() or "(no running containers)")


def require_memory() -> None:
    report_memory("before the stack")
    free = free_host_memory()
    if free is not None and free < MIN_FREE_BYTES:
        pytest.skip(
            f"only {free / 2**30:.2f} GiB of host memory is free; the running-stack "
            "tests need about 1.5 GiB, so they were skipped rather than push the PC "
            "into swap"
        )


# --- the project ---------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def built() -> None:
    """Build both images once per session."""
    env = compose_env(CLEAR_BACKUP_DIR=str(ROOT))
    done = docker("compose", "-f", str(COMPOSE_FILE), "build", env=env, timeout=1800)
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-4000:]


def throwaway_identity(folder: Path) -> Path:
    done = docker(
        "run", "--rm", "--network", "none", "--entrypoint", "age-keygen", ENGINE_IMAGE, check=True
    )
    path = folder / "backup_identity.txt"
    path.write_text(done.stdout, encoding="ascii")
    path.chmod(0o644)  # read by uid 10001 inside the container; throwaway key only
    return path


def no_keys(folder: Path) -> dict[str, str]:
    """Two empty OpenRouter key files and an empty push key: the worker's secrets must exist,
    and empty means no key (for the push key: reminders off).

    No stack test ever holds a real key.
    """
    env: dict[str, str] = {}
    for var, name in (
        ("CLEAR_OPENROUTER_KEY_FILE", "openrouter_key.txt"),
        ("CLEAR_OPENROUTER_KEY_2_FILE", "openrouter_key_2.txt"),
        ("CLEAR_PUSH_KEY_FILE", "push_key.pem"),
    ):
        path = folder / name
        path.write_text("", encoding="ascii")
        path.chmod(0o644)  # read by uid 10001 inside the container; empty file only
        env[var] = str(path)
    return env


@dataclass
class Stack:
    name: str
    port: int
    env: dict[str, str]
    backup_dir: Path
    cookie: str | None = None
    files: list[str] = field(default_factory=lambda: ["-f", str(COMPOSE_FILE)])
    _clients: list[httpx.Client] = field(default_factory=list)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def compose(
        self, *args: str, input_text: str | None = None, timeout: float = 600
    ) -> subprocess.CompletedProcess[str]:
        return docker(
            "compose",
            "-p",
            self.name,
            *self.files,
            *args,
            env=self.env,
            input_text=input_text,
            timeout=timeout,
        )

    def exec(self, service: str, command: str) -> subprocess.CompletedProcess[str]:
        return self.compose("exec", "-T", service, "sh", "-c", command)

    def clear(
        self,
        service: str,
        *args: str,
        input_text: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """`python -m clear <args>` inside the running service's container."""
        env_args: list[str] = []
        for k, v in (extra_env or {}).items():
            env_args += ["-e", f"{k}={v}"]
        return self.compose(
            "exec", "-T", *env_args, service, "python", "-m", "clear", *args, input_text=input_text
        )

    def run_import(
        self, src: Path, *args: str, read_only: bool = True, entrypoint: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        """`import <args>` through the one-shot service, with `src` shared as /source for
        this run only (read-only unless a test asks otherwise)."""
        share = f"{src}:/source:ro" if read_only else f"{src}:/source"
        extra = ["--entrypoint", entrypoint] if entrypoint else []
        return self.compose(
            "--profile", "import", "run", "--rm", "-T", "-v", share, *extra, "import", *args
        )

    def client(self) -> httpx.Client:
        """A client that sends the session cookie itself: it is Secure, and this is plain http."""
        headers = {"Cookie": f"clear_session={self.cookie}"} if self.cookie else {}
        c = httpx.Client(base_url=self.base, headers=headers, timeout=30)
        self._clients.append(c)
        return c

    def sign_in(self) -> None:
        with httpx.Client(base_url=self.base, timeout=30) as c:
            r = c.post("/v1/session", json={"passphrase": PASSPHRASE})
        assert r.status_code == 204, r.text
        for raw in r.headers.get_list("set-cookie"):
            name, _, rest = raw.partition("=")
            if name.strip() == "clear_session":
                self.cookie = rest.split(";", 1)[0]
        assert self.cookie

    def wait_healthy(self, deadline_s: float = 120) -> None:
        deadline = time.monotonic() + deadline_s
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.base}/v1/health", timeout=5).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(1)
        raise AssertionError(f"the api did not become healthy through Caddy: {self.logs()}")

    def logs(self, service: str = "") -> str:
        args = ["logs", "--no-color"] + ([service] if service else [])
        done = self.compose(*args)
        return (done.stdout + done.stderr)[-6000:]

    def down(self) -> None:
        for c in self._clients:
            c.close()
        assert self.name.startswith("clear-test-")  # never anyone's real project
        self.compose("down", "-v", "--remove-orphans", "--timeout", "20")


def make_project(tmp: Path, **overrides: str) -> Stack:
    name = f"clear-test-{uuid.uuid4().hex[:10]}"
    backup_dir = tmp / "backup"
    backup_dir.mkdir()
    (backup_dir / ".clear-backup-target").write_text("", encoding="ascii")
    backup_dir.chmod(0o777)  # written by uid 10001 inside the container; throwaway folder
    reports = tmp / "import-reports"
    reports.mkdir()
    reports.chmod(0o777)  # written by uid 10001 inside the container; throwaway folder
    config = tmp / "clear.toml"
    config.write_text(TEST_CONFIG, encoding="utf-8")
    config.chmod(0o644)
    port = free_port()
    env = compose_env(
        CLEAR_PORT=str(port),
        CLEAR_BACKUP_DIR=str(backup_dir),
        CLEAR_CONFIG=str(config),
        CLEAR_BACKUP_IDENTITY_FILE=str(throwaway_identity(tmp)),
        CLEAR_IMPORT_REPORTS=str(reports),
        **no_keys(tmp),
        **overrides,
    )
    return Stack(name=name, port=port, env=env, backup_dir=backup_dir)


def wait_for_first_backup(stack: Stack, deadline_s: float = 120) -> None:
    """The backup service backs up at once on a fresh install; let that finish first."""
    deadline = time.monotonic() + deadline_s
    c = stack.client()
    while time.monotonic() < deadline:
        body = c.get("/v1/status").json()
        last = body.get("last_backup")
        if last and last["finished_at"] is not None:
            drill = body.get("last_restore_drill")
            if drill is None or drill["finished_at"] is not None:
                return
        time.sleep(1)
    raise AssertionError("the first backup did not finish: " + stack.logs("backup"))


def bring_up(s: Stack) -> None:
    """The whole stack up, the passphrase set, signed in, and the first backup done."""
    up = s.compose("up", "-d", "--wait", "--wait-timeout", "180")
    assert up.returncode == 0, up.stderr + s.logs()
    s.wait_healthy()
    done = s.clear(
        "api",
        "set-passphrase",
        input_text=f"{PASSPHRASE}\n{PASSPHRASE}\n",
        extra_env={"CLEAR_PASSPHRASE_STDIN": "1"},
    )
    assert done.returncode == 0, done.stdout + done.stderr
    s.sign_in()
    wait_for_first_backup(s)
    report_memory("with the stack up")


@pytest.fixture(scope="session")
def stack(built: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    require_memory()
    s = make_project(tmp_path_factory.mktemp("stack"))
    try:
        bring_up(s)
        yield s
    finally:
        s.down()
