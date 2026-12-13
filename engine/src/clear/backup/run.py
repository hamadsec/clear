"""One backup: consistent snapshots and new artifacts, encrypted with `age`, at the target.

Layout at the target:

    .clear-backup-target                      marker: the owner made this folder a target
    sets/<YYYYMMDDTHHMMSSZ>/<store>.db.age    one per database, and manifest.json.age
    sets/<YYYYMMDDTHHMMSSZ>/COMPLETE          empty, written last
    artifacts/<ab>/<digest>.age               holdings files
    artifacts-locked/<ab>/<digest>.age        locked files

A set without COMPLETE is never read, and the next run deletes it. Nothing at the target is
readable without the identity file.
"""

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from clear import __version__
from clear.artifacts import ArtifactDamaged, ArtifactMissing, ArtifactStore
from clear.backup import BackupBusy, NoCompleteBackup, NotABackupTarget, RestoreRefused
from clear.config import Config
from clear.db import open_db
from clear.items import visible_count
from clear.loops import open_ops
from clear.runs import record_run
from clear.stores import Store, artifact_root, db_path

MARKER = ".clear-backup-target"
COMPLETE = "COMPLETE"
DATABASES = (Store.HOLDINGS, Store.LOCKED, Store.AUDIT, Store.OPS)
ARTIFACT_DIRS = {Store.HOLDINGS: "artifacts", Store.LOCKED: "artifacts-locked"}
MANIFEST_KEYS = {Store.HOLDINGS: "artifacts", Store.LOCKED: "artifacts_locked"}
CHUNK = 1024 * 1024
SET_NAME = re.compile(r"(\d{8}T\d{6}Z)(?:-(\d+))?")


class AgeFailed(Exception):
    """The age program reported an error."""


@dataclass(frozen=True)
class BackupReport:
    set_name: str
    databases: dict[str, int]
    artifacts_new: int
    artifacts_total: int
    damaged: list[str]


# --- files -------------------------------------------------------------------------------


def fsync_path(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def mkdirs_synced(path: Path) -> None:
    """Create `path` and any missing parents, fsyncing each parent that gained an entry."""
    missing: list[Path] = []
    p = path
    while not p.exists():
        missing.append(p)
        p = p.parent
    for d in reversed(missing):
        d.mkdir(exist_ok=True)
        fsync_path(d.parent)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def empty_folder(folder: Path) -> None:
    if not folder.exists():
        return
    for child in folder.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


@contextlib.contextmanager
def exclusive(scratch: Path) -> Iterator[None]:
    """Hold the scratch folder for one backup or drill; a second one is refused (BackupBusy)."""
    scratch.mkdir(parents=True, exist_ok=True)
    fd = os.open(scratch, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                raise BackupBusy("another backup or restore drill is running") from None
            raise
        yield
    finally:
        os.close(fd)


# --- age ---------------------------------------------------------------------------------


def _age(args: list[str], what: str) -> bytes:
    done = subprocess.run(args, capture_output=True, check=False)  # noqa: S603 - fixed argv
    if done.returncode != 0:
        reason = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise AgeFailed(f"age could not {what}: {reason[0] if reason else 'no reason given'}")
    return done.stdout


def recipient_of(identity_file: Path) -> str:
    out = _age(["age-keygen", "-y", str(identity_file)], "read the backup identity file")
    return out.decode("ascii").strip().splitlines()[0]


def encrypt(src: Path, dest: Path, recipient: str) -> None:
    """Encrypt to `<dest>.partial`, fsync, rename into place, fsync the folder."""
    partial = dest.with_name(dest.name + ".partial")
    partial.unlink(missing_ok=True)
    _age(["age", "-r", recipient, "-o", str(partial), str(src)], f"encrypt {dest.name}")
    fsync_path(partial)
    os.replace(partial, dest)
    fsync_path(dest.parent)


def decrypt(src: Path, dest: Path, identity_file: Path) -> None:
    _age(["age", "-d", "-i", str(identity_file), "-o", str(dest), str(src)], f"decrypt {src.name}")


def decrypt_bytes(src: Path, identity_file: Path) -> bytes:
    return _age(["age", "-d", "-i", str(identity_file), str(src)], f"decrypt {src.name}")


# --- the target --------------------------------------------------------------------------


def require_target(target: Path) -> None:
    if not (target / MARKER).is_file():
        raise NotABackupTarget(
            f"this folder is not a Clear backup target: {target} has no {MARKER} file"
        )


def set_key(name: str) -> tuple[datetime, int] | None:
    """When the set was made and its same-second number; None if `name` is not a set name."""
    m = SET_NAME.fullmatch(name)
    if m is None:
        return None
    try:
        made = datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ")
    except ValueError:
        return None
    return made, int(m.group(2)) if m.group(2) else 1


def _sets(target: Path) -> list[Path]:
    """Folders in sets/ named like a set, oldest first; anything else there is ignored."""
    sets = target / "sets"
    if not sets.is_dir():
        return []
    keyed = [(k, d) for d in sets.iterdir() if d.is_dir() and (k := set_key(d.name)) is not None]
    return [d for _, d in sorted(keyed)]


def complete_sets(target: Path) -> list[Path]:
    """Finished sets, oldest first."""
    return [d for d in _sets(target) if (d / COMPLETE).is_file()]


def pick_set(target: Path, set_name: str | None) -> Path:
    if set_name is not None and set_key(set_name) is None:
        raise RestoreRefused(
            f"{set_name!r} is not a backup set name; names look like 20270110T010000Z"
        )
    require_target(target)
    found = complete_sets(target)
    if set_name is None:
        if not found:
            raise NoCompleteBackup(f"there is no finished backup set in {target}")
        return found[-1]
    for d in found:
        if d.name == set_name:
            return d
    raise NoCompleteBackup(f"there is no finished backup set named {set_name!r} in {target}")


def artifact_target(target: Path, store: Store, digest: str) -> Path:
    return target / ARTIFACT_DIRS[store] / digest[0:2] / f"{digest}.age"


def _new_set_dir(target: Path, now: datetime) -> Path:
    sets = target / "sets"
    mkdirs_synced(sets)
    base = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    # Past every set of the same second, so a new set always sorts after the ones before it,
    # even when an earlier name in that second has been deleted.
    taken = [set_key(d.name) for d in _sets(target) if d.name.startswith(base)]
    n = max((k[1] + 1 for k in taken if k is not None), default=1)
    while True:
        d = sets / (base if n == 1 else f"{base}-{n}")
        try:
            d.mkdir()
        except FileExistsError:
            n += 1
            continue
        fsync_path(sets)
        return d


def _delete_incomplete_sets(target: Path) -> None:
    for d in _sets(target):
        if not (d / COMPLETE).is_file():
            shutil.rmtree(d)


def _delete_set(d: Path) -> None:
    """COMPLETE goes first, so a crash part-way leaves an incomplete set, never a broken one."""
    (d / COMPLETE).unlink()
    fsync_path(d)
    shutil.rmtree(d)


# --- snapshots ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Snapshot:
    path: Path
    schema: int
    items: int | None
    digests: list[str]


def _snapshot(cfg: Config, store: Store, scratch: Path) -> _Snapshot:
    """Copy the live database at one point in time, through a read-only connection."""
    dest = scratch / f"{store.value}.db"
    src = open_db(db_path(cfg, store), readonly=True)
    try:
        dst = sqlite3.connect(dest, isolation_level=None)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode = DELETE")  # one self-contained file
            check = [r[0] for r in dst.execute("PRAGMA integrity_check")]
            if check != ["ok"]:
                raise sqlite3.DatabaseError(
                    f"the {store.value} snapshot failed its integrity check"
                )
            row = dst.execute("SELECT max(version) FROM schema_migrations").fetchone()
            schema = int(row[0] or 0)
            items: int | None = None
            digests: list[str] = []
            if store in ARTIFACT_DIRS:
                items = visible_count(dst)  # a pending import's items are not held yet
                digests = [
                    r[0]
                    for r in dst.execute(
                        "SELECT DISTINCT artifact_digest FROM original "
                        "WHERE artifact_digest IS NOT NULL ORDER BY artifact_digest"
                    )
                ]
        finally:
            dst.close()
    finally:
        src.close()
    return _Snapshot(dest, schema, items, digests)


# --- pruning -----------------------------------------------------------------------------


def _prune(target: Path, keep: int, identity_file: Path) -> None:
    """Keep the newest `keep` finished sets; then drop artifact files no kept set lists."""
    found = complete_sets(target)
    for d in found[: max(0, len(found) - keep)]:
        _delete_set(d)
    listed: dict[Store, set[str]] = {s: set() for s in ARTIFACT_DIRS}
    for d in complete_sets(target):
        try:
            manifest = json.loads(decrypt_bytes(d / "manifest.json.age", identity_file))
        except AgeFailed, ValueError:
            return  # a set we cannot read: keep every artifact rather than guess
        for store, key in MANIFEST_KEYS.items():
            listed[store].update(manifest.get(key, []))
    for store, folder_name in ARTIFACT_DIRS.items():
        folder = target / folder_name
        if not folder.is_dir():
            continue
        for sub in folder.iterdir():
            if not sub.is_dir():
                continue
            for f in sub.iterdir():
                if f.is_file() and f.name.removesuffix(".age") not in listed[store]:
                    f.unlink()


# --- one backup --------------------------------------------------------------------------


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _backup(cfg: Config, target: Path, identity_file: Path, scratch: Path) -> BackupReport:
    require_target(target)
    recipient = recipient_of(identity_file)
    _delete_incomplete_sets(target)
    empty_folder(scratch)
    now = datetime.now(UTC)
    snaps = {store: _snapshot(cfg, store, scratch) for store in DATABASES}

    set_dir = _new_set_dir(target, now)
    damaged: list[str] = []
    new = 0
    total = 0
    for store in ARTIFACT_DIRS:
        live = ArtifactStore(artifact_root(cfg, store), readonly=True)
        for digest in snaps[store].digests:
            total += 1
            dest = artifact_target(target, store, digest)
            if dest.is_file():
                continue
            try:
                live.verify(digest)
            except ArtifactMissing, ArtifactDamaged:
                damaged.append(digest)
                continue
            mkdirs_synced(dest.parent)
            encrypt(live.path(digest), dest, recipient)
            new += 1

    manifest: dict[str, Any] = {
        "format": 1,
        "created_at": _stamp(now),
        "engine": __version__,
        "schema": {s.value: snaps[s].schema for s in DATABASES},
        "databases": {
            s.value: {"sha256": sha256_file(snaps[s].path), "bytes": snaps[s].path.stat().st_size}
            for s in DATABASES
        },
        "items": {s.value: snaps[s].items for s in ARTIFACT_DIRS},
        MANIFEST_KEYS[Store.HOLDINGS]: snaps[Store.HOLDINGS].digests,
        MANIFEST_KEYS[Store.LOCKED]: snaps[Store.LOCKED].digests,
    }
    for store in DATABASES:
        encrypt(snaps[store].path, set_dir / f"{store.value}.db.age", recipient)
    manifest_file = scratch / "manifest.json"
    manifest_file.write_text(json.dumps(manifest, indent=1, sort_keys=True), encoding="utf-8")
    encrypt(manifest_file, set_dir / "manifest.json.age", recipient)

    complete = set_dir / COMPLETE
    complete.touch(exist_ok=False)
    fsync_path(complete)
    fsync_path(set_dir)

    _prune(target, cfg.backup_keep_nights, identity_file)
    return BackupReport(
        set_name=set_dir.name,
        databases={s.value: snaps[s].path.stat().st_size for s in DATABASES},
        artifacts_new=new,
        artifacts_total=total,
        damaged=damaged,
    )


def backup_once(cfg: Config, target: Path, identity_file: Path, scratch: Path) -> BackupReport:
    """Make one backup set and record it as a `backup` run; `failed` if any file was damaged.

    A failure raises after the run is recorded as `failed` with the reason. `scratch` is
    emptied whatever happens.
    """
    ops = open_ops(cfg)
    try:
        with record_run(ops, "backup", "backup") as run:
            with exclusive(scratch):
                try:
                    report = _backup(cfg, target, identity_file, scratch)
                finally:
                    empty_folder(scratch)
            detail: dict[str, Any] = {
                "set": report.set_name,
                "artifacts_new": report.artifacts_new,
                "artifacts_total": report.artifacts_total,
            }
            if report.damaged:
                run.result("failed", damaged=report.damaged, **detail)
            else:
                run.result("ok", **detail)
        return report
    finally:
        ops.close()
