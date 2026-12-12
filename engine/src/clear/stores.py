"""Store names and where their files live."""

from enum import StrEnum
from pathlib import Path

from clear.config import Config


class Store(StrEnum):
    HOLDINGS = "holdings"
    LOCKED = "locked"
    INDEX = "index"
    AUDIT = "audit"
    OPS = "ops"


def db_path(cfg: Config, store: Store) -> Path:
    return cfg.data_root / store.value / f"{store.value}.db"


def artifact_root(cfg: Config, store: Store) -> Path:
    if store is Store.HOLDINGS:
        return cfg.data_root / "holdings" / "artifacts"
    if store is Store.LOCKED:
        return cfg.data_root / "locked" / "artifacts-locked"
    raise ValueError(f"the {store.value} store has no artifact folder")
