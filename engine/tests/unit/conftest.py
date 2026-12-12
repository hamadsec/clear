"""Fixtures for the backup tests: a small installation and a throwaway age identity."""

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from clear.config import Config
from tests.unit.backup_helpers import MARKER_TEXT, Installation, build


@pytest.fixture(scope="session")
def age_identity(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("age") / "identity.txt"
    subprocess.run(  # noqa: S603
        ["age-keygen", "-o", str(path)],  # noqa: S607
        check=True,
        capture_output=True,
    )
    return path


@pytest.fixture
def installation(tmp_path: Path, age_identity: Path) -> Installation:
    """3 text items and 2 files in holdings, 1 file in locked (all made up)."""
    cfg = replace(Config(), data_root=tmp_path / "data", cycle_seconds=1)
    build(cfg)
    inst = Installation(cfg=cfg, ident=age_identity, scratch=tmp_path / "scratch")
    inst.capture(text=MARKER_TEXT)
    inst.capture(text="made-up note two")
    inst.capture(text="made-up note three")
    inst.capture(data=b"\x89PNG made-up picture one")
    inst.capture(data=b"\x89PNG made-up picture two")
    inst.capture(data=b"\x89PNG made-up locked picture", locked=True)
    return inst


@pytest.fixture
def target(tmp_path: Path) -> Path:
    t = tmp_path / "target"
    t.mkdir()
    (t / ".clear-backup-target").touch()
    return t
