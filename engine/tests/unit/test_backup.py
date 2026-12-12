import ast
import json
import sqlite3
import subprocess
import threading
from dataclasses import replace
from pathlib import Path

import pytest

import clear.backup
from clear.artifacts import ArtifactStore
from clear.backup import BackupBusy, NotABackupTarget
from clear.backup.drill import restore_drill
from clear.backup.restore import restore
from clear.backup.run import COMPLETE, backup_once, complete_sets, exclusive
from clear.runs import last_run
from clear.stores import Store, artifact_root, db_path
from tests.unit.backup_helpers import MARKER_TEXT, Installation, newest


def _files_at(target: Path, folder: str) -> set[str]:
    root = target / folder
    return {p.name for p in root.rglob("*") if p.is_file()} if root.is_dir() else set()


def test_backup_refuses_a_folder_without_the_marker(
    installation: Installation, tmp_path: Path
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(NotABackupTarget, match="not a Clear backup target"):
        backup_once(installation.cfg, empty, installation.ident, installation.scratch)
    assert list(empty.iterdir()) == []
    ops = installation.ops()
    try:
        row = last_run(ops, "backup", "backup")
        assert row is not None and row["result"] == "failed"
        assert "not a Clear backup target" in row["detail"]
    finally:
        ops.close()


def test_backup_report_and_layout(installation: Installation, target: Path) -> None:
    report = backup_once(installation.cfg, target, installation.ident, installation.scratch)
    assert report.damaged == []
    assert report.artifacts_new == 3 and report.artifacts_total == 3
    assert set(report.databases) == {"holdings", "locked", "audit", "ops"}
    s = newest(target)
    assert s.name == report.set_name
    assert sorted(p.name for p in s.iterdir()) == [
        "COMPLETE",
        "audit.db.age",
        "holdings.db.age",
        "locked.db.age",
        "manifest.json.age",
        "ops.db.age",
    ]
    assert (s / "COMPLETE").stat().st_size == 0
    assert len(_files_at(target, "artifacts")) == 2
    assert len(_files_at(target, "artifacts-locked")) == 1
    assert not any(p.name.endswith(".partial") for p in target.rglob("*"))
    ops = installation.ops()
    try:
        row = last_run(ops, "backup", "backup")
        assert row is not None and row["result"] == "ok"
    finally:
        ops.close()


def test_manifest_format(installation: Installation, target: Path) -> None:
    backup_once(installation.cfg, target, installation.ident, installation.scratch)
    argv = ["age", "-d", "-i", str(installation.ident), str(newest(target) / "manifest.json.age")]
    raw = subprocess.run(argv, check=True, capture_output=True).stdout  # noqa: S603
    m = json.loads(raw)
    assert m["format"] == 1
    assert m["created_at"].endswith("Z")
    assert m["engine"]
    assert m["schema"] == {"holdings": 1, "locked": 1, "audit": 1, "ops": 1}
    assert set(m["databases"]) == {"holdings", "locked", "audit", "ops"}
    assert all(len(d["sha256"]) == 64 and d["bytes"] > 0 for d in m["databases"].values())
    assert m["items"] == {"holdings": 5, "locked": 1}
    holdings = ArtifactStore(artifact_root(installation.cfg, Store.HOLDINGS))
    locked = ArtifactStore(artifact_root(installation.cfg, Store.LOCKED))
    assert sorted(m["artifacts"]) == sorted(holdings.digests())
    assert sorted(m["artifacts_locked"]) == sorted(locked.digests())


def test_nothing_readable_at_the_target(installation: Installation, target: Path) -> None:
    backup_once(installation.cfg, target, installation.ident, installation.scratch)
    files = [p for p in target.rglob("*") if p.is_file()]
    assert len(files) > 6
    assert all(
        MARKER_TEXT.encode() not in p.read_bytes()
        and b"SQLite format 3" not in p.read_bytes()
        and b"PNG" not in p.read_bytes()
        for p in files
    )


def test_backup_readable_without_clear(
    installation: Installation, target: Path, tmp_path: Path
) -> None:
    backup_once(installation.cfg, target, installation.ident, installation.scratch)
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "age",
            "-d",
            "-i",
            str(installation.ident),
            "-o",
            str(tmp_path / "h.db"),
            str(newest(target) / "holdings.db.age"),
        ],
        check=True,
    )
    conn = sqlite3.connect(tmp_path / "h.db")
    try:
        assert conn.execute("select count(*) from item").fetchone()[0] == 5
    finally:
        conn.close()


def test_second_backup_copies_only_new_artifacts(installation: Installation, target: Path) -> None:
    first = backup_once(installation.cfg, target, installation.ident, installation.scratch)
    assert first.artifacts_new == 3
    second = backup_once(installation.cfg, target, installation.ident, installation.scratch)
    assert second.artifacts_new == 0 and second.artifacts_total == 3
    installation.capture(data=b"\x89PNG made-up picture three")
    third = backup_once(installation.cfg, target, installation.ident, installation.scratch)
    assert third.artifacts_new == 1 and third.artifacts_total == 4
    assert len({first.set_name, second.set_name, third.set_name}) == 3


def test_backup_while_writes_continue_is_consistent(
    installation: Installation, target: Path, tmp_path: Path
) -> None:
    stop = threading.Event()
    written: list[int] = []
    errors: list[BaseException] = []

    def keep_writing() -> None:
        n = 0
        try:
            while not stop.is_set():
                n += 1
                if n % 2:
                    installation.capture(text=f"made-up running note {n}")
                else:
                    installation.capture(data=f"made-up running picture {n}".encode())
                written.append(n)
        except BaseException as e:
            errors.append(e)

    t = threading.Thread(target=keep_writing)
    t.start()
    try:
        for _ in range(2):
            backup_once(installation.cfg, target, installation.ident, installation.scratch)
    finally:
        stop.set()
        t.join(30)
    assert errors == []
    assert written, "the writer thread wrote nothing"

    new = tmp_path / "new"
    new_cfg = replace(installation.cfg, data_root=new)
    restore(target, None, installation.ident, new_cfg)  # verifies every listed artifact
    conn = sqlite3.connect(new / "holdings" / "holdings.db")
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        items = conn.execute("SELECT count(*) FROM item").fetchone()[0]
        joined = conn.execute(
            "SELECT count(*) FROM item JOIN original ON original.item_id = item.id"
        ).fetchone()[0]
        assert items == joined and items >= 5
        restored = ArtifactStore(new / "holdings" / "artifacts")
        for (digest,) in conn.execute(
            "SELECT artifact_digest FROM original WHERE artifact_digest IS NOT NULL"
        ):
            restored.verify(digest)
    finally:
        conn.close()


def test_con_6_3_damaged_artifact_is_named_and_the_rest_is_backed_up(
    installation: Installation, target: Path
) -> None:
    live = ArtifactStore(artifact_root(installation.cfg, Store.HOLDINGS))
    digests = sorted(live.digests())
    bad = digests[0]
    live.path(bad).write_bytes(b"made-up damage")
    report = backup_once(installation.cfg, target, installation.ident, installation.scratch)
    assert report.damaged == [bad]
    assert _files_at(target, "artifacts") == {f"{digests[1]}.age"}
    assert len(_files_at(target, "artifacts-locked")) == 1
    assert (newest(target) / "COMPLETE").is_file()
    ops = installation.ops()
    try:
        row = last_run(ops, "backup", "backup")
        assert row is not None and row["result"] == "failed"
        assert bad in row["detail"]
    finally:
        ops.close()


def test_old_sets_and_unreferenced_artifacts_are_pruned(
    installation: Installation, target: Path
) -> None:
    cfg = replace(installation.cfg, backup_keep_nights=2)
    gone = installation.capture(data=b"\x89PNG made-up picture to retract")
    assert gone.artifact_digest is not None
    first = backup_once(cfg, target, installation.ident, installation.scratch)
    assert f"{gone.artifact_digest}.age" in _files_at(target, "artifacts")
    installation.retract(gone.id)
    second = backup_once(cfg, target, installation.ident, installation.scratch)
    assert f"{gone.artifact_digest}.age" in _files_at(target, "artifacts")  # set 1 still kept
    third = backup_once(cfg, target, installation.ident, installation.scratch)
    sets = sorted(p.name for p in (target / "sets").iterdir())
    assert sets == sorted([second.set_name, third.set_name])
    assert first.set_name not in sets
    assert f"{gone.artifact_digest}.age" not in _files_at(target, "artifacts")
    assert len(_files_at(target, "artifacts")) == 2
    assert len(_files_at(target, "artifacts-locked")) == 1
    assert (target / ".clear-backup-target").is_file()


def test_incomplete_set_is_deleted_by_the_next_run(
    installation: Installation, target: Path
) -> None:
    backup_once(installation.cfg, target, installation.ident, installation.scratch)
    half = newest(target)
    (half / "COMPLETE").unlink()
    report = backup_once(installation.cfg, target, installation.ident, installation.scratch)
    assert [p.name for p in (target / "sets").iterdir()] == [report.set_name]
    assert not half.exists() or half.name == report.set_name


def test_scratch_is_empty_after_backup(
    installation: Installation, target: Path, tmp_path: Path
) -> None:
    (installation.scratch).mkdir(parents=True, exist_ok=True)
    (installation.scratch / "left-over").write_bytes(b"made-up")
    backup_once(installation.cfg, target, installation.ident, installation.scratch)
    assert list(installation.scratch.iterdir()) == []
    read_only = tmp_path / "read-only"
    read_only.mkdir()
    (read_only / ".clear-backup-target").touch()
    read_only.chmod(0o555)
    try:
        with pytest.raises(PermissionError):
            backup_once(installation.cfg, read_only, installation.ident, installation.scratch)
    finally:
        read_only.chmod(0o755)
    assert list(installation.scratch.iterdir()) == []


def test_a_second_backup_at_the_same_time_is_refused(
    installation: Installation, target: Path
) -> None:
    with exclusive(installation.scratch):
        with pytest.raises(BackupBusy):
            backup_once(installation.cfg, target, installation.ident, installation.scratch)


def test_backup_now_restore_drill_and_restore_commands(
    installation: Installation,
    target: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import clear.__main__ as cli

    i = installation
    monkeypatch.setattr(cli, "BACKUP_TARGET", target)
    monkeypatch.setattr(cli, "BACKUP_SCRATCH", i.scratch)
    monkeypatch.setenv("CLEAR_BACKUP_IDENTITY", str(i.ident))
    monkeypatch.setattr(cli, "load_config", lambda: i.cfg)
    assert cli.main(["restore-drill"]) == 1
    assert "no finished backup set" in capsys.readouterr().err
    assert cli.main(["backup-now"]) == 0
    assert "is complete" in capsys.readouterr().out
    assert cli.main(["restore-drill"]) == 0
    assert "passed: 6 items and 3 files" in capsys.readouterr().out
    assert cli.main(["restore"]) == 1
    assert "empty data folder" in capsys.readouterr().err
    new = replace(i.cfg, data_root=tmp_path / "new")
    monkeypatch.setattr(cli, "load_config", lambda: new)
    assert cli.main(["restore", "--set", newest(target).name]) == 0
    assert db_path(new, Store.HOLDINGS).is_file()


def test_an_interrupted_prune_leaves_an_incomplete_set_that_the_next_run_deletes(
    installation: Installation, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    i = installation
    cfg = replace(i.cfg, backup_keep_nights=1)
    old = backup_once(cfg, target, i.ident, i.scratch)

    def crash_after_one_file(path: Path, *args: object, **kwargs: object) -> None:
        # The last name first: COMPLETE would sort first, and must not survive by luck.
        last = sorted(p for p in Path(path).iterdir() if p.is_file())[-1]
        last.unlink()
        raise OSError("made-up crash while pruning")

    monkeypatch.setattr("clear.backup.run.shutil.rmtree", crash_after_one_file)
    with pytest.raises(OSError, match="made-up crash"):
        backup_once(cfg, target, i.ident, i.scratch)
    monkeypatch.undo()

    half = target / "sets" / old.set_name
    assert half.is_dir() and not (half / COMPLETE).exists()
    assert half not in complete_sets(target)
    newer = backup_once(cfg, target, i.ident, i.scratch)
    assert not half.exists()
    assert [d.name for d in complete_sets(target)] == [newer.set_name]


def test_a_stray_folder_in_sets_is_never_taken_for_a_set(
    installation: Installation, target: Path
) -> None:
    i = installation
    cfg = replace(i.cfg, backup_keep_nights=1)
    strays = ["notes", "99999999T999999Z", "20991231T235959Z-x"]
    for name in strays:
        d = target / "sets" / name
        d.mkdir(parents=True)
        (d / COMPLETE).touch()
        (d / "made-up.txt").write_bytes(b"made-up")
    (target / "sets" / "half-written").mkdir()  # no COMPLETE, and not a set name
    first = backup_once(cfg, target, i.ident, i.scratch)
    second = backup_once(cfg, target, i.ident, i.scratch)
    assert [d.name for d in complete_sets(target)] == [second.set_name]
    assert not (target / "sets" / first.set_name).exists()
    for name in [*strays, "half-written"]:
        assert (target / "sets" / name).is_dir()
    assert restore_drill(cfg, target, i.ident, i.scratch).set_name == second.set_name


def test_sets_are_ordered_by_time_then_number(target: Path) -> None:
    names = ["20270110T010000Z-10", "20270110T010000Z-2", "20270110T010000Z", "20261231T235959Z"]
    for name in names:
        (target / "sets" / name).mkdir(parents=True)
        (target / "sets" / name / COMPLETE).touch()
    assert [d.name for d in complete_sets(target)] == [
        "20261231T235959Z",
        "20270110T010000Z",
        "20270110T010000Z-2",
        "20270110T010000Z-10",
    ]


def _calls(name: str) -> list[tuple[str, ast.Call]]:
    """Every call to `name` (a plain name or an attribute) in the modules under clear/backup."""
    found: list[tuple[str, ast.Call]] = []
    for module in sorted(Path(clear.backup.__file__).parent.glob("*.py")):
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            called = ""
            if isinstance(f, ast.Name):
                called = f.id
            elif isinstance(f, ast.Attribute):
                called = f.attr
            if called == name:
                found.append((module.name, node))
    return found


def _readonly(call: ast.Call) -> bool:
    return any(
        k.arg == "readonly" and isinstance(k.value, ast.Constant) and k.value.value is True
        for k in call.keywords
    )


def test_backup_code_never_opens_a_writable_connection() -> None:
    """The backup mounts holdings, locked and audit read-write, because SQLite cannot open a
    WAL database through a read-only mount (Task 12). So read-only rests on this test:
    the live stores are opened only read-only, by every module under clear/backup."""
    opens = _calls("open_db")
    assert opens, "expected the backup to open the live databases through open_db"
    for module, call in opens:
        assert _readonly(call), f"{module}:{call.lineno} open_db without readonly=True"

    # Raw connections: read-only by URI, or the backup's own copy in scratch (`dest`).
    for module, call in _calls("connect"):
        arg = ast.unparse(call.args[0])
        assert "mode=ro" in arg or (module, arg) == ("run.py", "dest"), (
            f"{module}:{call.lineno} sqlite3.connect({arg}) is not read-only"
        )

    # Artifact folders of the live installation (`cfg`) are opened read-only too.
    live = [(m, c) for m, c in _calls("ArtifactStore") if "cfg" in ast.unparse(c.args[0])]
    assert live, "expected the backup to read the live artifact folders"
    for module, call in live:
        assert _readonly(call), f"{module}:{call.lineno} ArtifactStore on live data, writable"
