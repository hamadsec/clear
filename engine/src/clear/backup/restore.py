"""Reading a backup set back into a data folder: used by the restore drill and by restore.

Databases are decrypted to a temporary name, checked against the manifest, and linked into
place only if no file of that name exists: nothing already there is ever overwritten.
"""

import hashlib
import json
import os
import sqlite3
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.backup import RestoreIncomplete, RestoreRefused
from clear.backup.run import (
    ARTIFACT_DIRS,
    CHUNK,
    DATABASES,
    MANIFEST_KEYS,
    AgeFailed,
    artifact_target,
    decrypt,
    decrypt_bytes,
    fsync_path,
    mkdirs_synced,
    pick_set,
    sha256_file,
)
from clear.config import Config
from clear.stores import Store, artifact_root, db_path

# How to get back to an empty install. Restore runs in a container and cannot name the folder,
# so it names the rule; docs/install.md "If the restore stops" says the same.
START_AGAIN = (
    "To start again from an empty install: in the folder that holds this installation's "
    "compose.yaml, run `docker compose down -v`, then run the restore again (add --set NAME to "
    "try an older backup). Warning: `down -v` deletes all of Clear's data in the installation "
    "of that folder; run it only where the data is a restore you mean to throw away. Your "
    "backup folder and key are not touched."
)


@dataclass
class ReadBack:
    set_name: str
    manifest: dict[str, Any] = field(default_factory=dict)
    items: int = 0
    artifacts_checked: int = 0
    databases_placed: bool = False
    problems: list[str] = field(default_factory=list)


def _integrity(path: Path) -> list[str]:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        return [r[0] for r in conn.execute("PRAGMA integrity_check")]
    finally:
        conn.close()


def _read_database(
    set_dir: Path, store: Store, identity_file: Path, dest: Path, expected: dict[str, Any] | None
) -> tuple[Path | None, str | None]:
    """Decrypt one database next to `dest` and check it; return (temporary file, problem)."""
    name = f"{store.value}.db"
    mkdirs_synced(dest.parent)
    tmp = dest.with_name(f"{name}.{uuid.uuid7()}.restoring")
    try:
        decrypt(set_dir / f"{name}.age", tmp, identity_file)
    except AgeFailed:
        tmp.unlink(missing_ok=True)
        return None, f"{name} could not be decrypted"
    if expected is None:
        tmp.unlink()
        return None, f"{name} is not in the manifest"
    if tmp.stat().st_size != expected.get("bytes") or sha256_file(tmp) != expected.get("sha256"):
        tmp.unlink()
        return None, f"{name} does not match the checksum in the manifest"
    try:
        check = _integrity(tmp)
    except sqlite3.DatabaseError:
        check = ["not a database"]
    if check != ["ok"]:
        tmp.unlink()
        return None, f"{name} failed its integrity check"
    fsync_path(tmp)
    return tmp, None


def _read_artifact(
    target: Path, store: Store, digest: str, identity_file: Path, live: ArtifactStore
) -> str | None:
    """Decrypt one file into the artifact store and check its digest; return a problem."""
    try:
        final = live.path(digest)
    except ValueError:
        return f"the manifest lists a bad file name in {ARTIFACT_DIRS[store]}"
    tmp = live.root / "tmp" / f"{digest}.{uuid.uuid7()}.restoring"
    try:
        decrypt(artifact_target(target, store, digest), tmp, identity_file)
    except AgeFailed:
        tmp.unlink(missing_ok=True)
        return f"{ARTIFACT_DIRS[store]} file {digest} is missing or could not be decrypted"
    h = hashlib.sha256()
    with tmp.open("rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    if h.hexdigest() != digest:
        tmp.unlink()
        return f"{ARTIFACT_DIRS[store]} file {digest} does not match its digest"
    fsync_path(tmp)
    mkdirs_synced(final.parent)
    if final.exists():
        tmp.unlink()
    else:
        os.replace(tmp, final)
        fsync_path(final.parent)
    return None


def _place(tmp: Path, dest: Path) -> None:
    """Link the checked file into place; refuse if anything is already there."""
    try:
        os.link(tmp, dest)
    except FileExistsError:
        raise RestoreRefused(f"{dest} appeared while restoring; it was left untouched") from None
    finally:
        tmp.unlink(missing_ok=True)
    fsync_path(dest.parent)


def read_set(target: Path, set_dir: Path, identity_file: Path, dest: Config) -> ReadBack:
    """Read the set into `dest`'s data folder: artifacts, then the databases, then checks.

    The databases are placed only if every one of them reads back correctly. Every problem
    found is a line in `problems`; none of them names content.
    """
    out = ReadBack(set_name=set_dir.name)
    try:
        out.manifest = json.loads(decrypt_bytes(set_dir / "manifest.json.age", identity_file))
    except AgeFailed, ValueError:
        out.problems.append("the manifest could not be read")
        return out
    expected_dbs: dict[str, Any] = out.manifest.get("databases", {})

    temps: dict[Store, Path] = {}
    try:
        for store in DATABASES:
            tmp, problem = _read_database(
                set_dir, store, identity_file, db_path(dest, store), expected_dbs.get(store.value)
            )
            if problem is not None:
                out.problems.append(problem)
            elif tmp is not None:
                temps[store] = tmp

        for store, key in MANIFEST_KEYS.items():
            live = ArtifactStore(artifact_root(dest, store))
            for digest in out.manifest.get(key, []):
                out.artifacts_checked += 1
                problem = _read_artifact(target, store, digest, identity_file, live)
                if problem is not None:
                    out.problems.append(problem)

        if len(temps) != len(DATABASES):
            return out
        for store in DATABASES:
            _place(temps.pop(store), db_path(dest, store))
        out.databases_placed = True
    finally:
        for tmp in temps.values():
            tmp.unlink(missing_ok=True)

    audit = sqlite3.connect(f"file:{db_path(dest, Store.AUDIT).as_posix()}?mode=ro", uri=True)
    try:
        audit.row_factory = sqlite3.Row
        bad = AuditLog(audit, "backup").verify()
    finally:
        audit.close()
    if bad is not None:
        out.problems.append(f"the audit log's chain is broken at line {bad}")

    expected_items: dict[str, Any] = out.manifest.get("items", {})
    for store in ARTIFACT_DIRS:
        conn = sqlite3.connect(f"file:{db_path(dest, store).as_posix()}?mode=ro", uri=True)
        try:
            n = int(conn.execute("SELECT count(*) FROM item").fetchone()[0])
        finally:
            conn.close()
        out.items += n
        if n != expected_items.get(store.value):
            out.problems.append(
                f"{store.value} has {n} items; the manifest says {expected_items.get(store.value)}"
            )
    return out


def restore(target: Path, set_name: str | None, identity_file: Path, cfg: Config) -> None:
    """Write a backup set into `cfg`'s data folder, which must hold no database yet.

    `set_name` None means the newest finished set. Raises RestoreRefused (nothing written),
    NoCompleteBackup, or RestoreIncomplete (the message lists what could not be read back).
    """
    existing = [db_path(cfg, s) for s in DATABASES if db_path(cfg, s).exists()]
    if existing:
        names = ", ".join(str(p) for p in existing)
        raise RestoreRefused(
            f"Clear restores only into an empty data folder, and {names} already exists. "
            f"Nothing was changed. {START_AGAIN}"
        )
    set_dir = pick_set(target, set_name)
    result = read_set(target, set_dir, identity_file, cfg)
    if result.problems:
        if result.databases_placed:
            after = (
                "The databases were restored, with those problems in them. Starting Clear "
                f"now keeps what was restored. {START_AGAIN}"
            )
        else:
            after = (
                "No database was restored, so you can run the restore again at once, "
                "with --set NAME to try an older backup."
            )
        raise RestoreIncomplete(
            f"Set {result.set_name} did not read back whole. Problems: "
            + "; ".join(result.problems)
            + f". {after}"
        )
