"""Restore on a new machine (docs/install.md), end to end on a throwaway project (NFR-2.3).

Every byte stored here is made up (FR-21.10).
"""

import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.stack.conftest import (
    PASSPHRASE,
    Stack,
    docker,
    make_project,
    report_memory,
    require_memory,
    wait_for_first_backup,
)


@pytest.fixture
def restorable(built: None, tmp_path: Path) -> Iterator[Stack]:
    """A small project of its own: this test deletes its volumes half-way through."""
    require_memory()
    s = make_project(tmp_path)
    try:
        yield s
    finally:
        s.down()
        report_memory("after the restore project")


def _start(s: Stack) -> None:
    up = s.compose("up", "-d", "--wait", "--wait-timeout", "180")
    assert up.returncode == 0, up.stderr + s.logs()
    s.wait_healthy()


@pytest.mark.pc
def test_nfr_2_3_restore_on_a_new_machine_gives_everything_back(restorable: Stack) -> None:
    s = restorable
    _start(s)
    done = s.clear(
        "api",
        "set-passphrase",
        input_text=f"{PASSPHRASE}\n{PASSPHRASE}\n",
        extra_env={"CLEAR_PASSPHRASE_STDIN": "1"},
    )
    assert done.returncode == 0, done.stdout + done.stderr
    s.sign_in()
    wait_for_first_backup(s)

    c = s.client()
    note, secret = "made-up restore note", "made-up locked restore note"
    picture = b"\x89PNG made-up restore picture " + bytes(range(256))
    captured: dict[str, str] = {}
    r = c.post("/v1/captures", data={"text": note})
    assert r.status_code == 201, r.text
    captured["text"] = r.json()["id"]
    r = c.post("/v1/captures", files={"file": ("p.png", picture, "image/png")})
    assert r.status_code == 201, r.text
    captured["file"] = r.json()["id"]
    r = c.post("/v1/captures", data={"text": secret, "locked": "true"})
    assert r.status_code == 201, r.text
    captured["locked"] = r.json()["id"]
    assert c.get(f"/v1/items/{captured['locked']}").json()["layer"] == "locked"
    before = {k: c.get(f"/v1/items/{i}/original").content for k, i in captured.items()}
    assert before == {"text": note.encode(), "file": picture, "locked": secret.encode()}

    backup = s.clear("backup", "backup-now")
    assert backup.returncode == 0, backup.stdout + backup.stderr
    print(f"\nbackup-now: {backup.stdout.strip()}")

    # The old machine is gone: its volumes go, the backup folder and the key stay.
    assert s.name.startswith("clear-test-")
    gone = s.compose("down", "-v", "--timeout", "20")
    assert gone.returncode == 0, gone.stderr
    project = f"label=com.docker.compose.project={s.name}"
    volumes = docker("volume", "ls", "-q", "--filter", project)
    assert volumes.stdout.strip() == "", volumes.stdout
    assert any((s.backup_dir / "sets").iterdir())

    restored = s.compose("run", "--rm", "-T", "restore", timeout=900)
    print(f"restore: {restored.stdout.strip()} {restored.stderr.strip()}")
    assert restored.returncode == 0, restored.stdout + restored.stderr
    assert "Restored the newest backup" in restored.stdout

    again = s.compose("run", "--rm", "-T", "restore")
    assert again.returncode != 0  # restoring over data is refused, and says how to start again
    assert "docker compose down -v" in again.stderr, again.stderr

    _start(s)
    s.cookie = None
    s.sign_in()  # the passphrase came back with the data
    c = s.client()
    for kind, item_id in captured.items():
        r = c.get(f"/v1/items/{item_id}/original")
        assert r.status_code == 200, (kind, r.text)
        assert hashlib.sha256(r.content).digest() == hashlib.sha256(before[kind]).digest(), kind
    assert c.get(f"/v1/items/{captured['locked']}").json()["layer"] == "locked"
    assert c.get(f"/v1/items/{captured['text']}").json()["text"] == note
    print("restored and read back: text, file and locked text, bytes equal")
