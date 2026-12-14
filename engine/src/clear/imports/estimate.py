"""The estimate before an import (FR-14.12): how many files, how big, whether it fits, how long.

It writes nothing. Holdings is opened read-only and no ItemStore is made (constructing one
recovers, which writes; pre-flight F18). "Already held" is judged by path, size and modified
time against the entries of complete imports, not by digest: hashing the folder would take as
long as the import itself.
"""

import os
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from clear.config import Config
from clear.db import open_db
from clear.imports.batch import NOT_SELECTED, NotEnoughSpace, require_space
from clear.imports.source import (
    GROUPS,
    Found,
    Group,
    NotText,
    front_matter_date,
    read_note,
    select,
    walk_source,
)
from clear.items import storable_name
from clear.migrate import require_schema
from clear.stores import Store, db_path

# Seconds each file costs beyond reading its bytes: rows, fsync, the checks, the walk and the
# report. Task 8 measured 0.0144 and 0.0175 s on this PC, with captures running alongside
# (docs/measurements.md); rounded up, so the estimate errs long rather than short.
PER_FILE_SECONDS = 0.02
# At most this much of the folder is read to measure how fast it reads.
READ_SAMPLE_BYTES = 64 * 1024 * 1024
_CHUNK = 1024 * 1024

ALL_GROUPS: frozenset[Group] = frozenset(GROUPS.values())
ALREADY_HELD = "already imported (same path, size and time)"


@dataclass(frozen=True)
class Estimate:
    by_group: dict[str, tuple[int, int]]  # every group in the folder -> (files, bytes)
    by_kind: dict[str, tuple[int, int]]  # selected files only: kind -> (files, bytes)
    skipped_by_reason: dict[str, int]  # files no batch would take, by reason
    already_held: int
    flagged: int  # hidden or system files among the selected
    bytes_new: int
    free_bytes: int
    fits: bool
    dates_front_matter: int
    dates_modified_time: int
    date_problems: int
    seconds: float
    space_problem: str | None = None  # why it does not fit, in words


def _held(cfg: Config) -> set[tuple[str, int, int]]:
    """(rel_path, size, mtime_ns) of every file a complete import brought in."""
    path = db_path(cfg, Store.HOLDINGS)
    if not path.exists():
        return set()
    conn = open_db(path, readonly=True)
    try:
        require_schema(conn, Store.HOLDINGS)
        rows = conn.execute(
            "SELECT e.rel_path, e.byte_size, e.mtime_ns FROM import_entry e "
            "JOIN import_batch b ON b.id = e.batch_id "
            "WHERE b.status = 'complete' AND e.outcome = 'imported'"
        ).fetchall()
    finally:
        conn.close()
    return {(r[0], r[1], r[2]) for r in rows}


def _free_bytes(cfg: Config) -> int:
    st = os.statvfs(cfg.data_root / "holdings")
    return st.f_bavail * st.f_frsize


def _read_rate(source: Path, files: list[Found]) -> float | None:
    """Bytes per second reading up to READ_SAMPLE_BYTES of these files; None if none read."""
    total = 0
    started = time.monotonic()
    for f in files:
        if total >= READ_SAMPLE_BYTES:
            break
        try:
            with (source / f.rel_path).open("rb") as fh:
                while total < READ_SAMPLE_BYTES and (chunk := fh.read(_CHUNK)):
                    total += len(chunk)
        except OSError:
            continue  # the import itself says which file could not be read
    if total == 0:
        return None
    return total / max(time.monotonic() - started, 1e-6)


def _add(counts: dict[str, tuple[int, int]], key: str, size: int) -> None:
    n, b = counts.get(key, (0, 0))
    counts[key] = (n + 1, b + size)


def estimate(cfg: Config, source: Path, only: frozenset[Group] = ALL_GROUPS) -> Estimate:
    """Walk, classify and select as the import would, and measure; write nothing."""
    found = walk_source(source, cfg)
    by_group: dict[str, tuple[int, int]] = {}
    for f in found:
        if f.kind is not None:
            _add(by_group, GROUPS[f.kind], f.size)
    chosen = select(found, only)
    skipped = Counter(
        f.reason
        for f in chosen
        if f.kind is None and f.reason and not f.reason.startswith(NOT_SELECTED)
    )
    todo = [f for f in chosen if f.kind is not None]

    # Timed first, before the notes are read, so the cache does not flatter the rate.
    rate = _read_rate(source, todo)

    held = _held(cfg)
    by_kind: dict[str, tuple[int, int]] = {}
    already = flagged = bytes_new = 0
    from_front = problems = 0
    for f in todo:
        assert f.kind is not None  # noqa: S101 - todo holds files with a kind
        _add(by_kind, f.kind, f.size)
        if f.attention and ("hidden" in f.attention or "system file" in f.attention):
            flagged += 1
        if (storable_name(f.rel_path), f.size, f.mtime_ns) in held:
            already += 1
        else:
            bytes_new += f.size
        if f.kind == "note":
            try:
                text = read_note(source / f.rel_path)
            except NotText, OSError:
                continue
            when = front_matter_date(text, cfg.import_date_keys, cfg.timezone)
            if when.when is not None:
                from_front += 1
            elif when.problem is not None:
                problems += 1

    free = _free_bytes(cfg)
    problem: str | None = None
    try:
        # The same test the import makes before it copies: on every selected file's bytes.
        require_space(free, sum(f.size for f in todo))
    except NotEnoughSpace as e:
        problem = str(e)
    seconds = len(todo) * PER_FILE_SECONDS
    if rate is not None:
        seconds += bytes_new / rate
    return Estimate(
        by_group=by_group,
        by_kind=by_kind,
        skipped_by_reason=dict(skipped),
        already_held=already,
        flagged=flagged,
        bytes_new=bytes_new,
        free_bytes=free,
        fits=problem is None,
        dates_front_matter=from_front,
        dates_modified_time=len(todo) - from_front,
        date_problems=problems,
        seconds=seconds,
        space_problem=problem,
    )
