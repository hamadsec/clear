"""The running Compose project, driven from the host through Caddy and `docker compose exec`.

Every byte stored here is made up (FR-21.10).
"""

import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from tests.stack.conftest import COMPOSE_FILE, Stack, make_project, report_memory, require_memory

CYCLE_SECONDS = 2  # TEST_CONFIG's [worker] cycle_seconds
TEST_OVERRIDE = Path(__file__).with_name("compose.test.yaml")


# First: later tests make backups of their own.
def test_the_backup_service_backs_up_at_once_on_a_fresh_install(stack: Stack) -> None:
    last = stack.client().get("/v1/status").json()["last_backup"]
    assert last is not None
    assert last["result"] == "ok", stack.logs("backup")


def test_sign_in_capture_and_read_through_caddy(stack: Stack) -> None:
    c = stack.client()
    r = c.post("/v1/captures", data={"text": "made-up stack note"})
    assert r.status_code == 201, r.text
    note = r.json()["id"]
    picture = b"\x89PNG made-up stack picture"
    r = c.post("/v1/captures", files={"file": ("p.png", picture, "image/png")})
    assert r.status_code == 201, r.text
    photo = r.json()["id"]

    r = c.get(f"/v1/items/{note}")
    assert r.status_code == 200
    assert r.json()["text"] == "made-up stack note"
    r = c.get(f"/v1/items/{photo}/original")
    assert r.status_code == 200
    assert r.content == picture
    assert r.headers["content-type"].startswith("image/png")


def test_fr_11_4_worker_container_cannot_see_locked_files(stack: Stack) -> None:
    # The image has an empty /data/<store> folder for every store (it gives new volumes
    # their owner), so the proof is the store's file: there for the api, absent elsewhere.
    assert stack.exec("api", "ls /data/locked/locked.db").returncode == 0
    assert stack.exec("api", "ls /data/holdings/holdings.db").returncode == 0
    assert stack.exec("worker", "ls /data/locked/locked.db").returncode != 0
    assert stack.exec("worker", "ls /data/locked/artifacts-locked").returncode != 0
    assert stack.exec("connector-gmail", "ls /data/holdings/holdings.db").returncode != 0
    assert stack.exec("connector-gmail", "ls /data/locked/locked.db").returncode != 0


# Was test_backup_cannot_write_the_holdings. The mount had to become read-write (the
# readonly_wal tests below), so this checks the result instead: a backup changes no byte of
# the stores it copies. What it may open is pinned by the engine test
# test_backup_code_never_opens_a_writable_connection.
SUMS = (
    "find /data/holdings /data/locked /data/audit -type f "
    "! -name '*-wal' ! -name '*-shm' -exec sha256sum {} + | sort"
)


def test_backup_leaves_the_holdings_as_it_found_them(stack: Stack) -> None:
    c = stack.client()
    assert c.post("/v1/captures", data={"text": "made-up note before"}).status_code == 201
    r = c.post("/v1/captures", files={"file": ("p.png", b"\x89PNG made-up two", "image/png")})
    assert r.status_code == 201
    stack.compose("stop", "api")  # nothing else writes these stores
    try:
        before = stack.exec("backup", SUMS)
        assert before.returncode == 0 and "holdings.db" in before.stdout, before.stderr
        backup = stack.clear("backup", "backup-now")
        assert backup.returncode == 0, backup.stdout + backup.stderr
        after = stack.exec("backup", SUMS)
        assert after.stdout == before.stdout
        # Still no way in to the stores the backup has no business with.
        for path in ("/data/index/index.db", "/data/inbox", "/data/connector-secrets"):
            assert stack.exec("backup", f"ls -A {path} | grep -q .").returncode != 0, path
    finally:
        assert stack.compose("start", "api").returncode == 0
        stack.wait_healthy()


def _capture_many(stack: Stack, n: int, statuses: list[int], started: threading.Event) -> None:
    with httpx.Client(
        base_url=stack.base, headers={"Cookie": f"clear_session={stack.cookie}"}, timeout=60
    ) as c:
        for i in range(n):
            r = c.post("/v1/captures", data={"text": f"made-up burst note {i}"})
            statuses.append(r.status_code)
            if i == 10:
                started.set()
    started.set()


def test_readonly_wal_snapshot_while_the_api_writes(stack: Stack) -> None:
    statuses: list[int] = []
    started = threading.Event()
    writer = threading.Thread(target=_capture_many, args=(stack, 200, statuses, started))
    writer.start()
    try:
        assert started.wait(60)
        backup = stack.clear("backup", "backup-now")
        writes_during_backup = len(statuses)
    finally:
        writer.join(timeout=300)
    print(f"\nbackup-now: {backup.stdout.strip()} {backup.stderr.strip()}")
    print(f"captures stored before / when the backup ended: 11 / {writes_during_backup}")
    assert backup.returncode == 0, backup.stdout + backup.stderr
    assert statuses == [201] * 200
    drill = stack.clear("backup", "restore-drill")
    print(f"restore-drill: {drill.stdout.strip()} {drill.stderr.strip()}")
    assert drill.returncode == 0, drill.stdout + drill.stderr


def test_readonly_wal_snapshot_after_a_clean_api_stop(stack: Stack) -> None:
    stopped = stack.compose("stop", "api")
    assert stopped.returncode == 0, stopped.stderr
    try:
        listing = stack.exec("backup", "ls -a /data/holdings /data/locked /data/audit")
        print(f"\nafter the api stopped:\n{listing.stdout}")
        assert "-wal" not in listing.stdout
        assert "-shm" not in listing.stdout
        backup = stack.clear("backup", "backup-now")
        print(f"backup-now: {backup.stdout.strip()} {backup.stderr.strip()}")
        assert backup.returncode == 0, backup.stdout + backup.stderr
    finally:
        started = stack.compose("start", "api")
        assert started.returncode == 0, started.stderr
        stack.wait_healthy()


def test_all_four_services_report_running(stack: Stack) -> None:
    c = stack.client()
    deadline = time.monotonic() + 3 * CYCLE_SECONDS + 5
    states: dict[str, str] = {}
    while time.monotonic() < deadline:
        r = c.get("/v1/status")
        assert r.status_code == 200, r.text
        states = {s["service"]: s["state"] for s in r.json()["services"]}
        if set(states.values()) == {"running"}:
            break
        time.sleep(1)
    assert states == {
        "api": "running",
        "worker": "running",
        "connector-gmail": "running",
        "backup": "running",
    }


def test_security_headers_and_unknown_version(stack: Stack) -> None:
    c = stack.client()
    page = c.get("/")
    assert page.status_code == 200
    assert "Clear is running" in page.text
    assert "0.1.0" in page.text
    for r in (page, c.get("/v1/meta"), c.get("/some/page/the/app/routes")):
        assert r.headers["content-security-policy"] == "default-src 'self'"
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"
    assert "Clear is running" in c.get("/some/page/the/app/routes").text  # index fallback
    r = c.get("/v2/x")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "unsupported_contract_version"


def test_an_original_keeps_the_apis_own_stricter_policy(stack: Stack) -> None:
    c = stack.client()
    r = c.post("/v1/captures", files={"file": ("p.png", b"\x89PNG made-up", "image/png")})
    assert r.status_code == 201, r.text
    original = c.get(f"/v1/items/{r.json()['id']}/original")
    assert original.headers.get_list("content-security-policy") == [
        "sandbox; default-src 'none'; img-src 'self' data:; media-src 'self'"
    ]


def test_cross_site_post_is_refused_through_caddy(stack: Stack) -> None:
    r = stack.client().post(
        "/v1/captures",
        data={"text": "made-up cross-site note"},
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "cross_site_request"


def test_same_origin_post_through_caddy_is_accepted(stack: Stack) -> None:
    r = stack.client().post(
        "/v1/captures",
        data={"text": "made-up same-origin note"},
        headers={"Origin": stack.base},
    )
    assert r.status_code == 201, r.text


# --- a database in a shared folder (Architecture 9.3) ---------------------------------------


@pytest.fixture
def stack_with_bind_mount(built: None, tmp_path: Path) -> Iterator[Stack]:
    """A second, small project whose holdings come from a host folder instead of a volume."""
    require_memory()
    holdings = tmp_path / "holdings"
    holdings.mkdir()
    holdings.chmod(0o777)
    s = make_project(tmp_path, CLEAR_TEST_HOLDINGS_DIR=str(holdings))
    s.files = ["-f", str(COMPOSE_FILE), "-f", str(TEST_OVERRIDE)]
    try:
        yield s
    finally:
        s.down()
        report_memory("after the bind-mount project")


@pytest.mark.pc
def test_arch_9_3_refuses_a_database_in_a_shared_folder(stack_with_bind_mount: Stack) -> None:
    s = stack_with_bind_mount
    mounts = s.compose(
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--entrypoint",
        "sh",
        "api",
        "-c",
        "grep ' /data/holdings ' /proc/mounts",
    )
    print(f"\n/proc/mounts for the bind-mounted holdings folder: {mounts.stdout.strip()}")
    fstype = mounts.stdout.split()[2]
    print(f"filesystem type: {fstype}")
    run = s.compose("run", "--rm", "--no-deps", "-T", "api")
    output = run.stdout + run.stderr
    assert run.returncode != 0, output
    assert "named volume" in output, output
