import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from clear.backup import NoCompleteBackup, RestoreIncomplete, RestoreRefused
from clear.backup.restore import restore
from clear.backup.run import backup_once
from clear.stores import Store, db_path
from tests.unit.backup_helpers import Installation, newest, same_items_and_bytes


def test_nfr_2_3_backup_then_restore_gives_everything_back(
    installation: Installation, target: Path, tmp_path: Path
) -> None:
    i = installation
    backup_once(i.cfg, target, i.ident, i.scratch)
    restore(target, None, i.ident, replace(i.cfg, data_root=tmp_path / "new"))
    assert same_items_and_bytes(i, tmp_path / "new")
    leftovers = [p for p in (tmp_path / "new").rglob("*") if ".restoring" in p.name]
    assert leftovers == []


def test_restore_a_named_set(installation: Installation, target: Path, tmp_path: Path) -> None:
    i = installation
    first = backup_once(i.cfg, target, i.ident, i.scratch)
    i.capture(text="made-up note after the first backup")
    backup_once(i.cfg, target, i.ident, i.scratch)
    restore(target, first.set_name, i.ident, replace(i.cfg, data_root=tmp_path / "old"))
    import sqlite3

    conn = sqlite3.connect(tmp_path / "old" / "holdings" / "holdings.db")
    try:
        assert conn.execute("SELECT count(*) FROM item").fetchone()[0] == 5
    finally:
        conn.close()
    with pytest.raises(NoCompleteBackup):
        restore(target, "20000101T000000Z", i.ident, replace(i.cfg, data_root=tmp_path / "x"))


def test_restore_refuses_a_data_root_that_is_not_empty(
    installation: Installation, target: Path, tmp_path: Path
) -> None:
    i = installation
    backup_once(i.cfg, target, i.ident, i.scratch)
    before = {p: p.read_bytes() for p in i.cfg.data_root.rglob("*") if p.is_file()}
    with pytest.raises(RestoreRefused, match="empty data folder"):
        restore(target, None, i.ident, i.cfg)
    after = {p: p.read_bytes() for p in i.cfg.data_root.rglob("*") if p.is_file()}
    assert after == before

    only_ops = replace(i.cfg, data_root=tmp_path / "partly")
    db_path(only_ops, Store.OPS).parent.mkdir(parents=True)
    db_path(only_ops, Store.OPS).write_bytes(b"made-up")
    with pytest.raises(RestoreRefused):
        restore(target, None, i.ident, only_ops)
    assert db_path(only_ops, Store.OPS).read_bytes() == b"made-up"
    assert not db_path(only_ops, Store.HOLDINGS).exists()


def test_restore_of_a_damaged_set_places_no_database(
    installation: Installation, target: Path, tmp_path: Path
) -> None:
    i = installation
    backup_once(i.cfg, target, i.ident, i.scratch)
    (newest(target) / "audit.db.age").write_bytes(b"made-up damage")
    new = replace(i.cfg, data_root=tmp_path / "new")
    with pytest.raises(RestoreIncomplete, match="audit.db"):
        restore(target, None, i.ident, new)
    for store in (Store.HOLDINGS, Store.LOCKED, Store.AUDIT, Store.OPS):
        assert not db_path(new, store).exists()


def test_restore_refuses_a_name_that_is_not_a_set_name(
    installation: Installation, target: Path, tmp_path: Path
) -> None:
    i = installation
    backup_once(i.cfg, target, i.ident, i.scratch)
    stray = target / "sets" / "notes"
    stray.mkdir()
    (stray / "COMPLETE").touch()
    for name in ("../x", "notes", "..", "20270110T010000Z/../../x"):
        new = replace(i.cfg, data_root=tmp_path / "new")
        with pytest.raises(RestoreRefused, match="not a backup set name"):
            restore(target, name, i.ident, new)
        assert not (tmp_path / "new").exists()
    restore(target, None, i.ident, replace(i.cfg, data_root=tmp_path / "newest"))
    assert same_items_and_bytes(i, tmp_path / "newest")


def _says_how_to_start_again(message: str) -> None:
    assert "folder that holds this installation's compose.yaml" in message
    assert "`docker compose down -v`" in message
    assert "deletes all of Clear's data" in message
    assert "--set NAME" in message


def test_a_refusal_says_how_to_start_again_safely(installation: Installation, target: Path) -> None:
    i = installation
    backup_once(i.cfg, target, i.ident, i.scratch)
    with pytest.raises(RestoreRefused) as refused:
        restore(target, None, i.ident, i.cfg)
    _says_how_to_start_again(str(refused.value))


def test_a_partial_restore_can_be_started_again_from_an_empty_install(
    installation: Installation, target: Path, tmp_path: Path
) -> None:
    """Databases placed, a file missing: the message says how to start again, and that works."""
    i = installation
    backup_once(i.cfg, target, i.ident, i.scratch)
    damaged = next((target / "artifacts").rglob("*.age"))
    good = damaged.read_bytes()
    damaged.write_bytes(b"made-up damage")
    new = replace(i.cfg, data_root=tmp_path / "new")

    with pytest.raises(RestoreIncomplete) as partial:
        restore(target, None, i.ident, new)
    message = str(partial.value)
    assert damaged.stem in message
    assert "The databases were restored" in message
    _says_how_to_start_again(message)
    assert db_path(new, Store.HOLDINGS).exists()

    with pytest.raises(RestoreRefused) as again:  # a plain retry is refused, and says why
        restore(target, None, i.ident, new)
    _says_how_to_start_again(str(again.value))

    damaged.write_bytes(good)  # the owner finds a good copy of the backup folder
    shutil.rmtree(tmp_path / "new")  # what `docker compose down -v` does to the volumes
    restore(target, None, i.ident, new)
    assert same_items_and_bytes(i, tmp_path / "new")


def test_a_restore_that_placed_no_database_can_simply_run_again(
    installation: Installation, target: Path, tmp_path: Path
) -> None:
    i = installation
    backup_once(i.cfg, target, i.ident, i.scratch)
    damaged = newest(target) / "ops.db.age"
    good = damaged.read_bytes()
    damaged.write_bytes(b"made-up damage")
    new = replace(i.cfg, data_root=tmp_path / "new")
    with pytest.raises(RestoreIncomplete, match="run the restore again at once"):
        restore(target, None, i.ident, new)
    damaged.write_bytes(good)
    restore(target, None, i.ident, new)  # files left by the first run are reused, not refused
    assert same_items_and_bytes(i, tmp_path / "new")
