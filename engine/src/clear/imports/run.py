"""run_import: the whole import, in order, as one command that runs to its end.

A batch's items become visible in exactly one place: the single UPDATE that sets the batch
'complete', which runs only when every check of verify_batch has passed. Any problem, and any
error after the batch exists (disk full, an interrupt), reverts the batch instead.

What reaches the ops store and the raised errors names the check, the error class and counts,
never a path (pre-flight F14). Paths go only to `import_entry` and the report.
"""

import errno
import os
import secrets
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, NoReturn

from clear import __version__
from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.config import Config
from clear.db import check_filesystem, mount_options, open_db, write_tx
from clear.imports.batch import (
    ACTOR,
    DUPLICATE_REMOVED,
    SAME_CONTENT,
    BatchNotRunning,
    ImportOptions,
    NotEnoughSpace,
    copy_batch,
    start_batch,
)
from clear.imports.report import render_report
from clear.imports.revert import batch_state, recover_interrupted, revert_batch
from clear.imports.source import select, walk_source
from clear.imports.verify import Verification, verify_batch
from clear.layers import Actor
from clear.migrate import SchemaMismatch, require_schema
from clear.runs import RunHandle, record_run
from clear.stores import Store, artifact_root, db_path

COMPLETED = "Completed and verified."
OWNER = Actor("owner", ACTOR)
_STORES = (Store.HOLDINGS, Store.AUDIT, Store.OPS)


class ImportRefused(Exception):
    """The import did not start; nothing was written."""


class ImportFailed(Exception):
    """The import stopped with an error; its message holds no path. The batch was reverted,
    or, if the revert could not finish, is left for the next run to revert."""


@dataclass(frozen=True)
class BatchSummary:
    batch_id: str
    status: Literal["complete", "reverted"]
    outcome: str
    found: int
    imported: int
    skipped: int
    failed: int
    attention: int
    sample_size: int
    sample_mismatches: int
    report_where: str = ""  # where the report went, in plain words


# ----- helpers -----


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def open_store(cfg: Config, store: Store) -> sqlite3.Connection:
    """A read-write connection to a store the api has set up, at the expected schema."""
    path = db_path(cfg, store)
    if not path.exists():
        raise SchemaMismatch(
            f"The {store.value} store does not exist yet: the api has not set it up. "
            "Start the api first."
        )
    conn = open_db(path)
    try:
        require_schema(conn, store)
    except BaseException:
        conn.close()
        raise
    return conn


def require_read_only(source: Path, mounts_file: Path) -> None:
    """Refuse unless the folder is a mount of its own, mounted read-only (decision D2)."""
    options = mount_options(source, mounts_file=mounts_file)
    if options is None or "ro" not in options:
        raise ImportRefused(
            'The folder must be shared read-only (-v "<folder>:/source:ro"). Nothing was imported.'
        )


def _refuse_if_another_is_live(conn: sqlite3.Connection) -> None:
    """Another batch that is running, verifying or reverting and beat recently (F5)."""
    now = datetime.now(UTC)
    for row in conn.execute(
        "SELECT * FROM import_batch WHERE status IN ('running', 'verifying', 'reverting')"
    ):
        if batch_state(row, now) != "interrupted":
            raise ImportRefused(
                "Another import is running; wait for it to finish, then run this again. "
                "Nothing was imported."
            )


def _describe(exc: BaseException) -> str:
    """The error in words without a path: its class, and its code when it has one."""
    if isinstance(exc, NotEnoughSpace):
        return str(exc)  # sizes only
    if isinstance(exc, KeyboardInterrupt):
        return "Stopped before it finished (interrupted)"
    if isinstance(exc, BatchNotRunning):
        return "Stopped: another process took over this import"
    name = type(exc).__name__
    if isinstance(exc, OSError) and exc.errno is not None:
        return f"Stopped by an error: {name} ({errno.errorcode.get(exc.errno, exc.errno)})"
    code = getattr(exc, "sqlite_errorname", None)
    if isinstance(exc, sqlite3.Error) and code:
        return f"Stopped by an error: {name} ({code})"
    return f"Stopped by an error: {name}"


def _batch(conn: sqlite3.Connection, batch_id: str) -> sqlite3.Row:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM import_batch WHERE id = ?", (batch_id,)
    ).fetchone()
    if row is None:
        raise LookupError(f"no import {batch_id}")
    return row


def _complete(conn: sqlite3.Connection, batch_id: str, v: Verification) -> None:
    """The one update that makes every item of the batch visible.

    In the same transaction, a file skipped as the same content as an item that has since
    been removed (the owner retracted the capture while this batch ran: `same_as_item` went
    NULL) becomes a failed file whose reason says to run the import again. Its bytes are in
    no item, so calling it held would be false; the re-run finds no duplicate and brings it in.
    Under the write lock, a retract is either already seen here or comes after completion.
    """
    with write_tx(conn):
        conn.execute(
            "UPDATE import_entry SET outcome = 'failed', reason = ? WHERE batch_id = ? "
            "AND outcome = 'skipped' AND same_as_item IS NULL AND substr(reason, 1, ?) = ?",
            (DUPLICATE_REMOVED, batch_id, len(SAME_CONTENT), SAME_CONTENT),
        )
        n = conn.execute(
            "SELECT count(*), coalesce(sum(outcome = 'imported'), 0), "
            "coalesce(sum(outcome = 'skipped'), 0), coalesce(sum(outcome = 'failed'), 0), "
            "coalesce(sum(attention IS NOT NULL), 0) FROM import_entry WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
        cur = conn.execute(
            "UPDATE import_batch SET status = 'complete', finished_at = ?, beat_at = ?, "
            "sample_size = ?, sample_mismatches = ?, sample_seed = ?, outcome = ?, "
            "found = ?, imported = ?, skipped = ?, failed = ?, attention = ? "
            "WHERE id = ? AND status = 'verifying'",
            (
                _now(),
                _now(),
                v.sample_size,
                v.sample_mismatches,
                v.sample_seed,
                COMPLETED,
                *tuple(n),
                batch_id,
            ),
        )
        if cur.rowcount != 1:
            raise BatchNotRunning(f"import {batch_id} was taken from under it")


def _record_failure(
    conn: sqlite3.Connection, batch_id: str, outcome: str, v: Verification | None
) -> None:
    """Keep why the batch is reverted, and the sample, before the revert (it keeps both)."""
    with write_tx(conn):
        conn.execute(
            "UPDATE import_batch SET outcome = ?, sample_size = ?, sample_mismatches = ?, "
            "sample_seed = ? WHERE id = ? AND status IN ('running', 'verifying')",
            (
                outcome,
                None if v is None else v.sample_size,
                None if v is None else v.sample_mismatches,
                None if v is None else v.sample_seed,
                batch_id,
            ),
        )


def _write_report(reports_dir: Path | None, name: str, text: str) -> tuple[Path | None, str]:
    """Write the report into the folder; (path, "") or (None, why not)."""
    if reports_dir is None:
        return None, "no report folder was given"
    final = reports_dir / name
    tmp = reports_dir / f".{name}.{uuid.uuid7()}.partial"
    try:
        with tmp.open("x", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, final)
    except OSError as e:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return None, f"the report folder could not be written ({type(e).__name__})"
    return final, ""


def _report_name(batch: sqlite3.Row) -> str:
    return f"{_parse(batch['started_at']).strftime('%Y%m%dT%H%M%SZ')}-{batch['id']}.md"


def _detail(batch: sqlite3.Row) -> dict[str, object]:
    return {k: batch[k] for k in ("found", "imported", "skipped", "failed", "attention")} | {
        "batch_id": batch["id"]
    }


def _summary(
    batch: sqlite3.Row,
    status: Literal["complete", "reverted"],
    outcome: str,
    v: Verification | None,
    where: str,
) -> BatchSummary:
    return BatchSummary(
        batch_id=batch["id"],
        status=status,
        outcome=outcome,
        found=batch["found"],
        imported=batch["imported"],
        skipped=batch["skipped"],
        failed=batch["failed"],
        attention=batch["attention"],
        sample_size=0 if v is None else v.sample_size,
        sample_mismatches=0 if v is None else v.sample_mismatches,
        report_where=where,
    )


# ----- the run -----


@dataclass
class _Stores:
    cfg: Config
    holdings: sqlite3.Connection
    artifacts: ArtifactStore
    audit: AuditLog
    show_report: Callable[[Path], str] = str  # how the owner finds the report file


def _finish_complete(
    s: _Stores, batch_id: str, v: Verification, reports_dir: Path | None, run: RunHandle
) -> BatchSummary:
    batch = _batch(s.holdings, batch_id)
    where = ""
    try:
        report = render_report(s.holdings, batch_id, tz=s.cfg.timezone)
        with write_tx(s.holdings):
            s.holdings.execute(
                "UPDATE import_batch SET report = ? WHERE id = ?", (report, batch_id)
            )
        path, why = _write_report(reports_dir, _report_name(batch), report)
        if path is not None:
            where = f"The report is at {s.show_report(path)}."
        else:
            where = (
                f"The report was not saved as a file ({why}); it is kept in Clear only: "
                f"run 'import report {batch_id}' to read it."
            )
    except Exception as e:  # the batch is complete: a report problem does not undo it
        where = f"The report could not be made ({type(e).__name__}); the import is complete."
    run.result("ok", **_detail(batch))
    return _summary(batch, "complete", COMPLETED, v, where)


def _revert(
    s: _Stores,
    batch_id: str,
    outcome: str,
    v: Verification | None,
    reports_dir: Path | None,
    run: RunHandle,
) -> tuple[BatchSummary, BaseException | None]:
    """Report first (F2), then revert; the database keeps no report of a reverted batch."""
    problems: list[str] = []
    try:
        _record_failure(s.holdings, batch_id, outcome, v)
    except Exception as e:
        problems.append(f"the outcome could not be stored ({type(e).__name__})")
    batch = _batch(s.holdings, batch_id)
    where = ""
    try:
        report = render_report(s.holdings, batch_id, tz=s.cfg.timezone, outcome=outcome)
        path, why = _write_report(reports_dir, _report_name(batch), report)
        if path is not None:
            where = f"The report is at {s.show_report(path)}."
        else:
            print(report, flush=True)
            where = (
                f"The report was not saved as a file ({why}), so it was printed above; "
                "Clear keeps no report of an import it reverted."
            )
    except Exception as e:
        where = f"The report could not be made ({type(e).__name__})."
    revert_error: BaseException | None = None
    try:
        revert_batch(
            s.holdings,
            s.artifacts,
            s.audit,
            batch_id=batch_id,
            actor=OWNER,
            now=datetime.now(UTC),
            force_live=True,
        )
    except Exception as e:
        revert_error = e
    detail = _detail(batch)
    if revert_error is not None:
        detail["error"] = type(revert_error).__name__
    run.result("failed", **detail)
    return _summary(batch, "reverted", outcome, v, where), revert_error


def _go(s: _Stores, opts: ImportOptions, reports_dir: Path | None, run: RunHandle) -> BatchSummary:
    recover_interrupted(s.holdings, s.artifacts, s.audit, now=datetime.now(UTC))
    batch_id: str | None = None
    v: Verification | None = None
    error: BaseException | None = None
    completed = False
    try:
        found = select(walk_source(opts.source, s.cfg), opts.only)
        batch_id = start_batch(s.holdings, s.audit, opts, found, engine=__version__)
        copy_batch(s.cfg, s.holdings, s.artifacts, s.audit, batch_id, opts, found)
        seed = secrets.randbits(31)
        v = verify_batch(s.cfg, s.holdings, s.artifacts, batch_id, opts.source, seed=seed)
        if not v.problems:
            # The audit line first, then the rows: the same order as every other change.
            s.audit.append(actor=ACTOR, purpose=f"import:{batch_id}", op="import.complete")
            _complete(s.holdings, batch_id, v)
            completed = True
    except BaseException as e:
        error = e
    if completed:  # outside the try: nothing after the flip may revert a complete batch
        assert batch_id is not None and v is not None  # noqa: S101
        return _finish_complete(s, batch_id, v, reports_dir, run)

    if error is not None:
        outcome = _describe(error)
    else:  # the try block ends without returning only when verify found a problem
        assert v is not None and v.problems  # noqa: S101
        outcome = v.problems[0]
    if batch_id is None:  # the batch was never opened: there is nothing to revert
        run.result("failed", error=type(error).__name__)
        _reraise(error, outcome, None, reverted=False)
    summary, revert_error = _revert(s, batch_id, outcome, v, reports_dir, run)
    if error is None and revert_error is None:
        return summary
    _reraise(error, outcome, revert_error, reverted=revert_error is None)


def _reraise(
    error: BaseException | None,
    outcome: str,
    revert_error: BaseException | None,
    *,
    reverted: bool,
) -> NoReturn:
    """Raise without a path: an interrupt as itself, anything else as ImportFailed."""
    if revert_error is not None:
        message = (
            f"{outcome}. The undo did not finish ({type(revert_error).__name__}); run the "
            "import again once the cause is fixed, and it finishes the undo first."
        )
    elif reverted:
        message = f"{outcome}. The import was reverted; nothing from it stays in Clear."
    else:
        message = f"{outcome}. Nothing was imported."
    if error is not None and not isinstance(error, Exception):
        raise error  # KeyboardInterrupt, SystemExit: stop as asked
    raise ImportFailed(message) from (error or revert_error)


def run_import(
    cfg: Config,
    opts: ImportOptions,
    *,
    reports_dir: Path | None,
    mounts_file: Path = Path("/proc/mounts"),
    show_report: Callable[[Path], str] = str,
) -> BatchSummary:
    """Import the selected groups of `opts.source` as one batch: complete, or reverted.

    Raises ImportRefused (nothing written), SchemaMismatch or UnsafeFilesystem before
    starting, and ImportFailed (path-free) or KeyboardInterrupt after an error once started.
    A batch whose checks found a problem is reverted and returned with status 'reverted'.
    """
    for store in _STORES:
        check_filesystem(db_path(cfg, store).parent, mounts_file=mounts_file)
    conns: list[sqlite3.Connection] = []
    try:
        for store in _STORES:
            conns.append(open_store(cfg, store))
        holdings, audit_conn, ops = conns
        require_read_only(opts.source, mounts_file)
        _refuse_if_another_is_live(holdings)
        s = _Stores(
            cfg,
            holdings,
            ArtifactStore(artifact_root(cfg, Store.HOLDINGS)),
            AuditLog(audit_conn, "import"),
            show_report,
        )
        outcome: BatchSummary | None = None
        failure: BaseException | None = None
        with record_run(ops, "import", "import") as run:
            try:
                outcome = _go(s, opts, reports_dir, run)
            except BaseException as e:
                # Raised after the run is recorded, so record_run stores only our detail.
                failure = e
        if failure is not None:
            raise failure
        assert outcome is not None  # noqa: S101
        return outcome
    finally:
        for c in conns:
            c.close()
