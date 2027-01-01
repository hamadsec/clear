"""The running Compose project, driven from the host through Caddy and `docker compose exec`.

Every byte stored here is made up (FR-21.10).
"""

import re
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from tests.stack.conftest import (
    COMPOSE_FILE,
    ENGINE_IMAGE,
    PASSPHRASE,
    TEST_TAG,
    Stack,
    docker,
    make_project,
    report_memory,
    require_memory,
)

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
    # A read-only connection (the backup's) never removes the WAL files when it closes last; a
    # read-write close does. /v1/health opens every api store, so the api's close comes after
    # any earlier backup, whichever of that backup and the earlier captures finished first.
    stack.wait_healthy()
    # Since Phase 3 the worker writes holdings and audit too (readings, facts, audit lines), so
    # "every writer stopped cleanly" means the api and the worker.
    stopped = stack.compose("stop", "api", "worker")
    assert stopped.returncode == 0, stopped.stderr
    try:
        listing = stack.exec("backup", "ls -a /data/holdings /data/locked /data/audit")
        print(f"\nafter the api and the worker stopped:\n{listing.stdout}")
        assert "-wal" not in listing.stdout
        assert "-shm" not in listing.stdout
        backup = stack.clear("backup", "backup-now")
        print(f"backup-now: {backup.stdout.strip()} {backup.stderr.strip()}")
        assert backup.returncode == 0, backup.stdout + backup.stderr
    finally:
        started = stack.compose("start", "api", "worker")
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


def test_web_start_log_has_no_permission_noise(stack: Stack) -> None:
    """Caddy writes its autosave and instance id under /config and /data. Both are tmpfs mounts
    owned by the web user (uid 10001), so its start log has no `mkdir` permission line."""
    done = stack.compose("logs", "--no-color", "web")  # whole: stack.logs keeps only the end
    log = done.stdout + done.stderr
    assert "caddy" in log.lower()  # the log was read at all
    assert not [ln for ln in log.splitlines() if "mkdir" in ln or "permission denied" in ln]


def test_security_headers_and_unknown_version(stack: Stack) -> None:
    c = stack.client()
    page = c.get("/")
    assert page.status_code == 200
    assert "Clear is running" in page.text
    assert TEST_TAG in page.text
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


# --- the stand-in capture page (Task 14) ------------------------------------------------------


def test_page_is_served_and_loads_nothing_from_outside(stack: Stack) -> None:
    r = stack.client().get("/")
    assert r.status_code == 200
    assert r.headers["content-security-policy"] == "default-src 'self'"
    refs = re.findall(r"""\b(?:src|href)\s*=\s*["']([^"']*)["']""", r.text)
    assert refs, "the page loads its script and style sheet"
    for ref in refs:
        assert not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:|^//", ref), ref  # no scheme, no host
    assert "<script>" not in r.text and "<style" not in r.text  # nothing inline
    for ref in refs:
        asset = stack.client().get(ref)
        assert asset.status_code == 200, ref
        assert asset.headers["content-security-policy"] == "default-src 'self'"


def _item_ids(c: httpx.Client) -> set[str]:
    ids: set[str] = set()
    before: str | None = None
    while True:
        params: dict[str, str | int] = {"limit": 100}
        if before:
            params["before"] = before
        page = c.get("/v1/items", params=params).json()
        ids |= {item["id"] for item in page["items"]}
        before = page["next_before"]
        if not before:
            return ids


def _wait_for_new_items(c: httpx.Client, known: set[str], count: int) -> list[dict]:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        new = _item_ids(c) - known
        if len(new) >= count:
            return [c.get(f"/v1/items/{i}").json() for i in sorted(new)]
        time.sleep(0.5)
    raise AssertionError(f"expected {count} new item(s), found {len(_item_ids(c) - known)}")


# Step 6 of Task 14, automated: headless Chromium with a fake microphone drives the page.
@pytest.mark.pc
def test_page_captures_and_resends_after_the_engine_restarts(stack: Stack) -> None:
    from playwright.sync_api import expect, sync_playwright

    c = stack.client()
    known = _item_ids(c)
    csp_problems: list[str] = []
    note = f"made-up page note {uuid.uuid4().hex[:8]}"
    queued_note = f"made-up note while the engine is stopped {uuid.uuid4().hex[:8]}"
    with sync_playwright() as p:
        browser = p.chromium.launch(
            args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"]
        )
        try:
            context = browser.new_context()
            context.grant_permissions(["microphone"], origin=stack.base)
            page = context.new_page()
            page.on(
                "console",
                lambda m: csp_problems.append(m.text) if "Content Security" in m.text else None,
            )
            page.goto(stack.base)
            status = page.get_by_role("status")
            lock = page.get_by_role("switch", name="Lock")

            page.get_by_label("Passphrase").fill(PASSPHRASE)
            page.get_by_role("button", name="Sign in").click()

            page.get_by_label("Note").fill(note)
            page.get_by_role("button", name="Save").click()
            expect(status).to_have_text("Saved")
            (text_item,) = _wait_for_new_items(c, known, 1)
            assert text_item["text"] == note
            assert text_item["form"] == "text"
            known.add(text_item["id"])

            lock.check()
            page.locator("input[type=file]").set_input_files(
                {"name": "p.png", "mimeType": "image/png", "buffer": b"\x89PNG made-up page"}
            )
            (photo,) = _wait_for_new_items(c, known, 1)
            expect(status).to_have_text("Saved")
            expect(lock).not_to_be_checked()  # off again after every capture
            assert photo["form"] == "image"
            assert photo["media_type"].startswith("image/png")
            assert photo["layer"] == "locked"
            known.add(photo["id"])

            page.get_by_role("button", name="Record").click()
            page.get_by_role("button", name="Stop recording").wait_for()
            page.wait_for_timeout(1500)
            page.get_by_role("button", name="Stop recording").click()
            (voice,) = _wait_for_new_items(c, known, 1)
            expect(status).to_have_text("Saved")
            assert voice["form"] == "audio"
            assert voice["media_type"].startswith("audio/")
            assert voice["byte_size"] > 0
            known.add(voice["id"])
            print(f"\nrecording sent as {voice['media_type']}, {voice['byte_size']} bytes")

            assert stack.compose("stop", "api").returncode == 0
            try:
                page.get_by_label("Note").fill(queued_note)
                page.get_by_role("button", name="Save").click()
                expect(status).to_have_text("Not saved yet. Clear will keep trying.")
                page.wait_for_timeout(3000)  # at least one retry while it is still down
                expect(status).to_have_text("Not saved yet. Clear will keep trying.")
            finally:
                assert stack.compose("start", "api").returncode == 0
            started = time.monotonic()
            expect(status).to_have_text("Saved", timeout=120_000)  # nothing touched
            print(f"'Saved' appeared {time.monotonic() - started:.1f} s after the api started")
        finally:
            browser.close()
    stack.wait_healthy()
    matching = [
        item
        for item in (c.get(f"/v1/items/{i}").json() for i in _item_ids(c) - known)
        if item["text"] == queued_note
    ]
    assert len(matching) == 1, matching  # one item, not two
    assert matching[0]["client_capture_id"]
    assert csp_problems == []


# The word list is package data: the installed engine finds it, not a source tree (F34).
_WORD_LIST_CHECK = (
    "import clear.help.route as r; "
    "assert r.WORDS_FILE.is_file(), r.WORDS_FILE; "
    "assert '/opt/venv/' in str(r.WORDS_FILE), r.WORDS_FILE; "
    "assert r.matches_risk('made-up: i want to die'); "
    "assert not r.matches_risk('made-up: buy milk'); "
    "print('ok')"
)


def test_fr_16_8_the_word_list_ships_in_the_engine_image(built: None) -> None:
    done = docker(
        "run", "--rm", "--network", "none", "--entrypoint", "python", ENGINE_IMAGE,
        "-I", "-c", _WORD_LIST_CHECK,
    )  # fmt: skip
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stdout + done.stderr
