"""The import through its one-shot Compose service, driven from the host.

Its own throwaway project (pre-flight F23): importing corpora into the shared session stack
would change the item counts other stack tests rely on. Every byte imported is made up.
"""

import json
import os
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from tests.stack.conftest import Stack, make_project, report_memory, require_memory
from tests.stack.corpus import make_corpus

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
