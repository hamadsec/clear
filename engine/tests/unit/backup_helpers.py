"""Helpers for the backup tests: a small installation built through the real capture code."""

import io
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path

from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.capture import record_capture, retract
from clear.config import Config
from clear.db import open_db
from clear.items import Item, ItemStore
from clear.layers import Actor
from clear.migrate import migrate
from clear.stores import Store, artifact_root, db_path

OWNER = Actor("owner", "owner")
STORES = (Store.HOLDINGS, Store.LOCKED, Store.AUDIT, Store.OPS)
MARKER_TEXT = "zebra-quartz-7"


@dataclass
class Installation:
    cfg: Config
    ident: Path
    scratch: Path

    def _open(self) -> tuple[dict[Store, ItemStore], AuditLog, list[sqlite3.Connection]]:
        conns = {s: open_db(db_path(self.cfg, s)) for s in (Store.HOLDINGS, Store.LOCKED)}
        stores = {
            s: ItemStore(c, ArtifactStore(artifact_root(self.cfg, s)), recover=False)
            for s, c in conns.items()
        }
        audit_conn = open_db(db_path(self.cfg, Store.AUDIT))
        return stores, AuditLog(audit_conn, "test"), [*conns.values(), audit_conn]

    def capture(
        self, *, text: str | None = None, data: bytes | None = None, locked: bool = False
    ) -> Item:
        stores, audit, conns = self._open()
        try:
            item, _ = record_capture(
                stores,
                audit,
                self.cfg,
                actor=OWNER,
                text=text,
                file=io.BytesIO(data) if data is not None else None,
                media_type="image/png" if data is not None else None,
                locked=locked,
                captured_at=None,
                client_capture_id=None,
            )
            return item
        finally:
            for c in conns:
                c.close()

    def retract(self, item_id: str) -> None:
        stores, audit, conns = self._open()
        try:
            assert retract(stores, audit, actor=OWNER, item_id=item_id)
        finally:
            for c in conns:
                c.close()

    def ops(self) -> sqlite3.Connection:
        return open_db(db_path(self.cfg, Store.OPS), readonly=True)


def build(cfg: Config) -> None:
    for store in STORES:
        conn = open_db(db_path(cfg, store))
        try:
            migrate(conn, store)
            if store in (Store.HOLDINGS, Store.LOCKED):
                ItemStore(conn, ArtifactStore(artifact_root(cfg, store)))
        finally:
            conn.close()


def newest(target: Path) -> Path:
    sets = sorted((target / "sets").iterdir(), key=lambda d: d.name)
    return sets[-1]


def _rows(cfg: Config, store: Store) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(f"file:{db_path(cfg, store).as_posix()}?mode=ro", uri=True)
    try:
        sql = {
            Store.HOLDINGS: "SELECT * FROM item JOIN original ON original.item_id = item.id "
            "ORDER BY item.id",
            Store.LOCKED: "SELECT * FROM item JOIN original ON original.item_id = item.id "
            "ORDER BY item.id",
            Store.AUDIT: "SELECT * FROM audit ORDER BY seq",
        }[store]
        return [tuple(r) for r in conn.execute(sql)]
    finally:
        conn.close()


def same_items_and_bytes(inst: Installation, new_root: Path) -> bool:
    new = replace(inst.cfg, data_root=new_root)
    for store in (Store.HOLDINGS, Store.LOCKED, Store.AUDIT):
        if _rows(inst.cfg, store) != _rows(new, store):
            return False
    for store in (Store.HOLDINGS, Store.LOCKED):
        old_files = ArtifactStore(artifact_root(inst.cfg, store))
        new_files = ArtifactStore(artifact_root(new, store))
        digests = list(old_files.digests())
        if digests != list(new_files.digests()) or not digests:
            return False
        for d in digests:
            if old_files.path(d).read_bytes() != new_files.path(d).read_bytes():
                return False
    return True
