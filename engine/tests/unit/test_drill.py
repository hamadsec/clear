import sqlite3
from pathlib import Path

import pytest

from clear.backup import NoCompleteBackup
from clear.backup.drill import restore_drill
from clear.backup.run import backup_once
from clear.runs import last_run
from clear.stores import Store, db_path
from tests.unit.backup_helpers import Installation, newest


def _last(inst: Installation, kind: str) -> sqlite3.Row:
    ops = inst.ops()
    try:
        row = last_run(ops, "backup", kind)
        assert row is not None
        return row
    finally:
        ops.close()


def test_nfr_2_4_drill_passes_on_a_good_backup_and_is_recorded(
    installation: Installation, target: Path
) -> None:
    i = installation
    backup_once(i.cfg, target, i.ident, i.scratch)
    r = restore_drill(i.cfg, target, i.ident, i.scratch)
    assert r.problems == [] and r.items == 6 and r.artifacts_checked == 3
    assert r.set_name == newest(target).name
    assert _last(i, "restore_drill")["result"] == "ok"


def test_interrupted_set_is_never_used(installation: Installation, target: Path) -> None:
    i = installation
    backup_once(i.cfg, target, i.ident, i.scratch)
    (newest(target) / "COMPLETE").unlink()
    with pytest.raises(NoCompleteBackup):
        restore_drill(i.cfg, target, i.ident, i.scratch)
    assert _last(i, "restore_drill")["result"] == "failed"


def test_drill_reads_the_newest_finished_set(installation: Installation, target: Path) -> None:
    i = installation
    good = backup_once(i.cfg, target, i.ident, i.scratch)
    backup_once(i.cfg, target, i.ident, i.scratch)
    (newest(target) / "COMPLETE").unlink()
    r = restore_drill(i.cfg, target, i.ident, i.scratch)
    assert r.set_name == good.set_name and r.problems == []


def test_drill_catches_a_damaged_backup(installation: Installation, target: Path) -> None:
    i = installation
    backup_once(i.cfg, target, i.ident, i.scratch)
    victim = sorted((target / "artifacts").rglob("*.age"))[0]
    data = bytearray(victim.read_bytes())
    data[-5] ^= 0xFF
    victim.write_bytes(bytes(data))
    r = restore_drill(i.cfg, target, i.ident, i.scratch)
    digest = victim.name.removesuffix(".age")
    assert len(r.problems) == 1 and digest in r.problems[0]
    row = _last(i, "restore_drill")
    assert row["result"] == "failed" and digest in row["detail"]


def test_drill_catches_a_damaged_database(installation: Installation, target: Path) -> None:
    i = installation
    backup_once(i.cfg, target, i.ident, i.scratch)
    victim = newest(target) / "locked.db.age"
    data = bytearray(victim.read_bytes())
    data[-5] ^= 0xFF
    victim.write_bytes(bytes(data))
    r = restore_drill(i.cfg, target, i.ident, i.scratch)
    assert any("locked.db" in p for p in r.problems)
    assert _last(i, "restore_drill")["result"] == "failed"


def test_drill_catches_a_tampered_audit_log(installation: Installation, target: Path) -> None:
    i = installation
    conn = sqlite3.connect(db_path(i.cfg, Store.AUDIT))
    try:
        conn.execute("DROP TRIGGER audit_no_update")
        conn.execute("UPDATE audit SET purpose = 'made-up tamper' WHERE seq = 2")
        conn.commit()
    finally:
        conn.close()
    backup_once(i.cfg, target, i.ident, i.scratch)
    r = restore_drill(i.cfg, target, i.ident, i.scratch)
    assert r.problems == ["the audit log's chain is broken at line 2"]
    assert _last(i, "restore_drill")["result"] == "failed"


def test_scratch_is_empty_afterwards(installation: Installation, target: Path) -> None:
    i = installation
    backup_once(i.cfg, target, i.ident, i.scratch)
    assert list(i.scratch.iterdir()) == []
    restore_drill(i.cfg, target, i.ident, i.scratch)
    assert list(i.scratch.iterdir()) == []
    victim = sorted((target / "artifacts").rglob("*.age"))[0]
    victim.write_bytes(b"made-up damage")
    assert restore_drill(i.cfg, target, i.ident, i.scratch).problems
    assert list(i.scratch.iterdir()) == []
    (newest(target) / "COMPLETE").unlink()
    with pytest.raises(NoCompleteBackup):
        restore_drill(i.cfg, target, i.ident, i.scratch)
    assert list(i.scratch.iterdir()) == []


def test_drill_does_not_touch_live_data(installation: Installation, target: Path) -> None:
    i = installation
    backup_once(i.cfg, target, i.ident, i.scratch)
    before = {p: p.stat().st_mtime_ns for p in i.cfg.data_root.rglob("*") if p.is_file()}
    before = {p: m for p, m in before.items() if p.parent.name != "ops"}
    restore_drill(i.cfg, target, i.ident, i.scratch)
    after = {p: p.stat().st_mtime_ns for p in before}
    assert after == before
