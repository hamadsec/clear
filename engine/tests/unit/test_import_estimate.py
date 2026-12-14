"""The estimate before an import (FR-14.12): counts, size, time, and it writes nothing."""

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from clear.config import Config
from clear.imports.batch import ImportOptions
from clear.imports.estimate import ALL_GROUPS, PER_FILE_SECONDS, estimate
from clear.imports.run import run_import
from clear.stores import Store, db_path
from tests.unit.backup_helpers import build
from tests.unit.import_helpers import PNG, fake_mounts, make

NOTES = {
    "notes/a.md": b"---\ndate: 2026-03-01\n---\nmade-up A ![p](../pics/p.png)\n",
    "notes/b.md": b"\xef\xbb\xbfmade-up B\r\nline\r\n",
    "notes/c.md": b"---\ncreated: not a date\n---\nmade-up C\n",
    "notes/päivä.md": b"---\ndate: 2026-04-02T10:00\n---\nmade-up D\n",
}


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    c = replace(Config(), data_root=tmp_path / "data", timezone="Europe/Helsinki")
    build(c)
    return c


@pytest.fixture
def src(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    for rel, data in NOTES.items():
        make(root / rel, data)
    make(root / "pics/p.png", PNG)
    make(root / "docs/r.pdf", b"%PDF-1.4 made-up")
    make(root / "data.csv", b"a,b\n1,2\n")
    make(root / ".obsidian/app.json", b"{}")
    make(root / "empty.txt", b"")
    return root


def files_in(root: Path) -> int:
    return sum(1 for p in root.rglob("*") if p.is_file())


def snapshot(cfg: Config) -> dict[str, str]:
    """Digests of the main database files and every file outside them (not -wal/-shm)."""
    out: dict[str, str] = {}
    for p in sorted(cfg.data_root.rglob("*")):
        if p.is_file() and not p.name.endswith(("-wal", "-shm")):
            out[p.relative_to(cfg.data_root).as_posix()] = hashlib.sha256(
                p.read_bytes()
            ).hexdigest()
    return out


def test_fr_14_12_estimate_counts_and_fits(src: Path, cfg: Config) -> None:
    e = estimate(cfg, src)
    assert e.by_kind["note"][0] == 4 and e.fits and e.seconds > 0
    assert e.by_kind["image"] == (1, len(PNG))
    assert e.skipped_by_reason == {"empty file": 1}
    assert e.already_held == 0 and e.flagged == 1  # .obsidian/app.json
    assert e.bytes_new == sum(n for _, n in e.by_kind.values())
    assert (e.dates_front_matter, e.dates_modified_time, e.date_problems) == (2, 6, 1)
    assert e.seconds >= 8 * PER_FILE_SECONDS
    assert e.free_bytes > 0


def test_fr_14_12_per_file_cost_is_the_measured_one_rounded_up() -> None:
    # Task 8 measured 0.0144 and 0.0175 s a file on the owner's PC (docs/measurements.md).
    # Rounded up: the estimate came out 13 % and 36 % over the real time, the side to err on.
    assert PER_FILE_SECONDS == 0.02


def test_d3_estimate_for_one_group_still_shows_the_whole_folder(src: Path, cfg: Config) -> None:
    e = estimate(cfg, src, frozenset({"notes"}))
    assert set(e.by_kind) == {"note"}
    # Files skipped for a real reason have no kind, so no group (pre-flight F19).
    real = sum(e.skipped_by_reason.values())
    assert sum(n for n, _ in e.by_group.values()) + real == files_in(src)
    assert e.by_group["photos"] == (1, len(PNG)) and e.by_group["notes"][0] == 4
    assert e.flagged == 0 and e.bytes_new == e.by_kind["note"][1]
    assert ALL_GROUPS == frozenset({"notes", "documents", "photos", "audio", "other"})


def test_estimate_writes_nothing(src: Path, cfg: Config) -> None:
    before = snapshot(cfg)
    assert any(k.endswith("holdings.db") for k in before)
    estimate(cfg, src)
    assert snapshot(cfg) == before


def test_estimate_counts_what_an_earlier_import_brought(
    src: Path, cfg: Config, tmp_path: Path
) -> None:
    mounts = fake_mounts(tmp_path / "proc", src)
    opts = ImportOptions(name="made-up", layer="own", source=src, only=frozenset({"photos"}))
    run_import(cfg, opts, reports_dir=None, mounts_file=mounts)
    e = estimate(cfg, src)
    assert e.already_held == 1
    assert e.bytes_new == sum(n for _, n in e.by_kind.values()) - len(PNG)
    (src / "pics/p.png").write_bytes(PNG + b" changed")  # a changed file is new again
    assert estimate(cfg, src).already_held == 0


def test_estimate_of_a_store_not_set_up_yet(src: Path, tmp_path: Path) -> None:
    cfg = replace(Config(), data_root=tmp_path / "empty")
    (cfg.data_root / "holdings").mkdir(parents=True)
    e = estimate(cfg, src)
    assert e.already_held == 0 and e.by_kind["note"][0] == 4
    assert not db_path(cfg, Store.HOLDINGS).exists()
