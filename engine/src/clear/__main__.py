import argparse
import getpass
import json
import os
import signal
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from clear import __version__
from clear.auth import WeakPassphrase, set_passphrase
from clear.config import Config, load_config
from clear.db import UnsafeFilesystem, open_db
from clear.migrate import SchemaMismatch, migrate
from clear.stores import Store, db_path

if TYPE_CHECKING:
    import sqlite3

    from clear.imports.estimate import Estimate
    from clear.imports.run import BatchSummary
    from clear.imports.source import Group


def _line(text: str) -> str:
    return text.removesuffix("\n").removesuffix("\r")


def _passphrase_twice() -> tuple[str, str]:
    """From the terminal; or, with CLEAR_PASSPHRASE_STDIN=1, two lines of stdin (automation).

    Never from the command line, where it would show in the process list and shell history.
    """
    if os.environ.get("CLEAR_PASSPHRASE_STDIN") == "1":
        return _line(sys.stdin.readline()), _line(sys.stdin.readline())
    return getpass.getpass("New passphrase: "), getpass.getpass("Again: ")


def _set_passphrase() -> int:
    cfg = load_config()
    conn = open_db(db_path(cfg, Store.OPS))
    try:
        migrate(conn, Store.OPS)
        first, again = _passphrase_twice()
        if first != again:
            print("The two entries do not match. Nothing was changed.", file=sys.stderr)
            return 1
        try:
            set_passphrase(conn, first)
        except WeakPassphrase as e:
            print(f"{e}. Nothing was changed.", file=sys.stderr)
            return 1
    finally:
        conn.close()
    print("Passphrase set. Every signed-in device must sign in again.")
    return 0


def _api() -> int:
    import uvicorn

    from clear.api.app import create_app

    cfg = load_config()
    # One worker; uvicorn stops gracefully on SIGTERM. Paths carry item ids, not content,
    # but the access log stays off to keep logs quiet.
    uvicorn.run(
        create_app(cfg),
        host="0.0.0.0",  # noqa: S104 - inside the container; Caddy is the only way in
        port=8000,
        workers=1,
        proxy_headers=False,
        access_log=False,
    )
    return 0


def _openapi() -> int:
    from clear.api.app import create_app
    from clear.config import Config

    print(json.dumps(create_app(Config()).openapi(), indent=2, sort_keys=True))
    return 0


def _loop(run: Callable[..., None]) -> int:
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    cfg: Config = load_config()
    try:
        run(cfg, stop=stop)
    except (SchemaMismatch, UnsafeFilesystem) as e:
        print(" ".join(str(e).split()), file=sys.stderr)
        return 1
    return 0


def _worker() -> int:
    from clear.loops import run_worker

    return _loop(run_worker)


def _connector_gmail() -> int:
    from clear.loops import run_connector

    return _loop(run_connector)


BACKUP_TARGET = Path("/backup")
BACKUP_SCRATCH = Path("/data/backup-scratch")


def _identity() -> Path:
    return Path(os.environ.get("CLEAR_BACKUP_IDENTITY", "/run/secrets/backup_identity"))


def _plain(e: BaseException) -> str:
    return " ".join(f"{type(e).__name__}: {e}".split())


def _backup_service() -> int:
    from clear.backup.schedule import run_backup_service

    def run(cfg: Config, *, stop: threading.Event) -> None:
        run_backup_service(cfg, BACKUP_TARGET, _identity(), BACKUP_SCRATCH, stop=stop)

    return _loop(run)


def _backup_now() -> int:
    from clear.backup.run import backup_once

    try:
        r = backup_once(load_config(), BACKUP_TARGET, _identity(), BACKUP_SCRATCH)
    except Exception as e:
        print(f"The backup failed: {_plain(e)}", file=sys.stderr)
        return 1
    if r.damaged:
        print(
            f"Backup {r.set_name} is complete except {len(r.damaged)} damaged file(s), which "
            f"were not backed up: {', '.join(r.damaged)}",
            file=sys.stderr,
        )
        return 1
    print(
        f"Backup {r.set_name} is complete: {r.artifacts_new} new file(s), "
        f"{r.artifacts_total} in all."
    )
    return 0


def _restore_drill() -> int:
    from clear.backup.drill import restore_drill

    try:
        r = restore_drill(load_config(), BACKUP_TARGET, _identity(), BACKUP_SCRATCH)
    except Exception as e:
        print(f"The restore drill failed: {_plain(e)}", file=sys.stderr)
        return 1
    if r.problems:
        print(
            f"The restore drill of {r.set_name} found {len(r.problems)} problem(s): "
            + "; ".join(r.problems),
            file=sys.stderr,
        )
        return 1
    print(
        f"The restore drill of {r.set_name} passed: {r.items} items and "
        f"{r.artifacts_checked} files read back."
    )
    return 0


def _restore(set_name: str | None) -> int:
    from clear.backup.restore import restore

    cfg = load_config()
    try:
        restore(BACKUP_TARGET, set_name, _identity(), cfg)
    except Exception as e:
        print(f"The restore failed: {_plain(e)}", file=sys.stderr)
        return 1
    print(f"Restored {set_name or 'the newest backup'} into {cfg.data_root}.")
    return 0


# ----- import (Phase 2) ----------------------------------------------------------------------

# Inside the one-shot `import` service: the owner's folder, given with -v on each run
# (decision D2), and the install folder's import-reports, bound by compose.yaml.
IMPORT_SOURCE = Path("/source")
IMPORT_REPORTS = Path("/reports")
MOUNTS = Path("/proc/mounts")

GROUP_ORDER = ("notes", "documents", "photos", "audio", "other")
LAYER_HELP = "Say --layer own (you wrote it) or --layer external (someone else did)"
_LAYERS: dict[str, Literal["own", "external"]] = {"own": "own", "external": "external"}
_KIND_WORDS = {
    "note": ("note", "notes"),
    "document": ("document", "documents"),
    "image": ("picture", "pictures"),
    "audio": ("audio file", "audio files"),
    "text": ("text file", "text files"),
    "file": ("other file", "other files"),
}


class _Refused(Exception):
    """A request the command turns down before anything is written (exit 2)."""


def _count(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _mb(n: int) -> str:
    return f"{n / 1024**2:.1f} MB"


def _gb(n: int) -> str:
    return f"{n / 1024**3:.2f} GB"


def _about(seconds: float) -> str:
    if seconds < 90:
        return f"about {_count(max(1, round(seconds)), 'second')}"
    if seconds < 90 * 60:
        return f"about {_count(round(seconds / 60), 'minute')}"
    return f"about {seconds / 3600:.1f} hours"


def _groups(text: str | None) -> frozenset[Group]:
    if text is None:
        return frozenset(cast("list[Group]", list(GROUP_ORDER)))
    names = [n.strip() for n in text.split(",")]
    unknown = [n for n in names if n not in GROUP_ORDER]
    if unknown or not names:
        raise _Refused(
            f"Unknown group {', '.join(repr(n) for n in unknown)}. "
            f"The groups are: {', '.join(GROUP_ORDER)}."
        )
    return frozenset(cast("list[Group]", names))


def _in_order(groups: frozenset[Group]) -> list[str]:
    return [g for g in GROUP_ORDER if g in groups]


def _confirm(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() == "yes"
    except EOFError, KeyboardInterrupt:
        return False


def _print_estimate(e: Estimate, only: frozenset[Group]) -> tuple[int, int, int]:
    """Print the estimate; return (files selected, their bytes, files left for another batch)."""
    total = sum(n for n, _ in e.by_group.values()) + sum(e.skipped_by_reason.values())
    print(f"{_count(total, 'file')} in the folder:")
    for g in GROUP_ORDER:
        if g in e.by_group:
            n, b = e.by_group[g]
            print(f"  {g}: {_count(n, 'file')}, {_mb(b)}")
    for reason, n in sorted(e.skipped_by_reason.items()):
        print(f"  not taken by any batch: {_count(n, 'file')} ({reason})")
    print()
    print(f"For {', '.join(_in_order(only))}:")
    files = size = 0
    for kind, (one, many) in _KIND_WORDS.items():
        if kind in e.by_kind:
            n, b = e.by_kind[kind]
            files, size = files + n, size + b
            print(f"  {_count(n, one, many)}, {_mb(b)}")
    if not e.by_kind:
        print("  nothing")
    print(f"  Already imported (same path, size and time): {_count(e.already_held, 'file')}")
    if e.flagged:
        print(
            f"  Hidden or system files: {e.flagged} (they are imported, and the report names them)"
        )
    dates = (
        f"  Dates: {e.dates_front_matter} from front matter, {e.dates_modified_time} from "
        "file modified times"
    )
    if e.date_problems:
        dates += f"; {_count(e.date_problems, 'note')} with a front matter date that is not a date"
    print(dates)
    print(
        f"  New to Clear: {_mb(e.bytes_new)}. Free space: {_gb(e.free_bytes)}. "
        f"Fits: {'yes' if e.fits else 'no'}"
    )
    print(f"  Time: {_about(e.seconds)}")
    left = sum(n for g, (n, _) in e.by_group.items() if g not in only)
    return files, size, left


def _import_estimate(only: frozenset[Group]) -> int:
    from clear.imports.estimate import estimate
    from clear.imports.run import require_read_only

    require_read_only(IMPORT_SOURCE, MOUNTS)
    e = estimate(load_config(), IMPORT_SOURCE, only)
    _print_estimate(e, only)
    if not e.fits:
        print(e.space_problem, file=sys.stderr)
    return 0


def _summary_lines(s: BatchSummary) -> list[str]:
    first = "Completed and verified." if s.status == "complete" else f"Reverted: {s.outcome}"
    lines = [
        first,
        f"Found {_count(s.found, 'file')}: {s.imported} imported, {s.skipped} skipped, "
        f"{s.failed} failed.",
    ]
    if s.attention:
        lines.append(f"{_count(s.attention, 'file')} to look at: see the report.")
    if s.sample_size:
        lines.append(
            f"Read back {_count(s.sample_size, 'file')} at random against the folder: "
            f"{_count(s.sample_mismatches, 'difference')}."
        )
    lines.append(f"Import {s.batch_id}.")
    if s.report_where:
        lines.append(s.report_where)
    return lines


def _raise_interrupt(*_: object) -> None:
    raise KeyboardInterrupt


def _show_report(path: Path) -> str:
    """Where the owner finds a report written to /reports: the folder as compose.yaml was
    given it (CLEAR_IMPORT_REPORTS), never the container's path."""
    folder = os.environ.get("CLEAR_IMPORT_REPORTS_SHOWN", "").strip()
    if not folder:
        return str(path)
    sep = "\\" if "\\" in folder else "/"
    absolute = folder.startswith(("/", "\\")) or (len(folder) > 1 and folder[1] == ":")
    if absolute:
        return f"{folder.rstrip('/' + sep)}{sep}{path.name}"
    relative = folder.removeprefix("./").removeprefix(".\\").rstrip("/" + sep)
    return f"{relative}{sep}{path.name} in your Clear install folder"


def _batch_ids(cfg: Config) -> set[str]:
    conn = _holdings_read_only(cfg)
    try:
        return {r[0] for r in conn.execute("SELECT id FROM import_batch")}
    finally:
        conn.close()


def _after_interrupt(cfg: Config, before: set[str]) -> tuple[str, int]:
    """What an interrupted run left, in words, and the exit code: by the state of its batch."""
    conn = _holdings_read_only(cfg)
    try:
        rows = conn.execute(
            "SELECT id, status FROM import_batch ORDER BY started_at DESC, id DESC"
        ).fetchall()
    finally:
        conn.close()
    mine = [r for r in rows if r["id"] not in before]
    if not mine:
        return "Stopped before the import started (interrupted). Nothing was imported.", 2
    batch_id, status = mine[0]["id"], mine[0]["status"]
    if status == "complete":
        return (
            f"Stopped after the import had completed (interrupted). Import {batch_id} is "
            f"complete and stays; run 'import report {batch_id}' to read its report.",
            0,
        )
    if status == "reverted":
        return (
            f"Stopped before it finished (interrupted). Import {batch_id} was undone; nothing "
            "from it stays in Clear.",
            1,
        )
    return (
        f"Stopped before it finished (interrupted). Import {batch_id} is not complete, so none "
        "of it shows in Clear; the next 'import run' undoes it first.",
        1,
    )


def _import_run(name: str, layer: str | None, only: frozenset[Group], yes: bool) -> int:
    from clear.imports.batch import ImportOptions
    from clear.imports.estimate import estimate
    from clear.imports.run import ImportFailed, require_read_only, run_import

    chosen = _LAYERS.get(layer or "")
    if chosen is None:
        raise _Refused(LAYER_HELP + ".")
    cfg = load_config()
    require_read_only(IMPORT_SOURCE, MOUNTS)
    e = estimate(cfg, IMPORT_SOURCE, only)
    files, size, left = _print_estimate(e, only)
    print()
    if not e.fits:
        raise _Refused(f"{e.space_problem} Nothing was imported.")
    if files == 0:
        raise _Refused(f"There is nothing to import in {', '.join(_in_order(only))}.")
    prompt = (
        f"Import {_count(files, 'file')} ({_gb(size)}) from {', '.join(_in_order(only))} "
        f"as {layer}? "
    )
    if left:
        prompt += f"The other {_count(left, 'file')} in the folder are left for another batch. "
    prompt += "Type yes: "
    if not yes and not _confirm(prompt):
        print("Nothing was imported.")
        return 2
    opts = ImportOptions(name=name, layer=chosen, source=IMPORT_SOURCE, only=only)
    reports = IMPORT_REPORTS if IMPORT_REPORTS.is_dir() else None
    known = _batch_ids(cfg)
    # Docker stops a container with SIGTERM: stop like Ctrl-C, so the batch is reverted
    # (pre-flight F15). Anything that outlasts the grace period is reverted by the next run.
    before = signal.signal(signal.SIGTERM, _raise_interrupt)
    try:
        s = run_import(cfg, opts, reports_dir=reports, mounts_file=MOUNTS, show_report=_show_report)
    except ImportFailed as err:
        print(" ".join(str(err).split()), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        signal.signal(signal.SIGTERM, before)
        message, code = _after_interrupt(cfg, known)
        print(message, file=sys.stderr)
        return code
    finally:
        signal.signal(signal.SIGTERM, before)
    print("\n".join(_summary_lines(s)))
    return 0 if s.status == "complete" else 1


def _batch_line(row: sqlite3.Row, tz: str) -> str:
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    from clear.imports.revert import batch_state

    started = datetime.strptime(row["started_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    state = batch_state(row, datetime.now(UTC))
    return (
        f"{started.astimezone(ZoneInfo(tz)):%Y-%m-%d %H:%M}  {row['name']}  {row['layer']}  "
        f"{state}  {row['found']} found, {row['imported']} imported, {row['skipped']} skipped, "
        f"{row['failed']} failed  {row['id']}"
    )


def _holdings_read_only(cfg: Config) -> sqlite3.Connection:
    from clear.migrate import require_schema

    path = db_path(cfg, Store.HOLDINGS)
    if not path.exists():
        raise SchemaMismatch("Clear has no holdings yet: start the api first.")
    conn = open_db(path, readonly=True)
    try:
        require_schema(conn, Store.HOLDINGS)
    except BaseException:
        conn.close()
        raise
    return conn


def _import_list() -> int:
    cfg = load_config()
    conn = _holdings_read_only(cfg)
    try:
        rows = conn.execute(
            "SELECT * FROM import_batch ORDER BY started_at DESC, id DESC"
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        print("No imports yet.")
    for row in rows:
        print(_batch_line(row, cfg.timezone))
    return 0


def _import_report(batch_id: str) -> int:
    conn = _holdings_read_only(load_config())
    try:
        row = conn.execute(
            "SELECT status, report FROM import_batch WHERE id = ?", (batch_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise _Refused(f"There is no import {batch_id}.")
    if row["report"] is None:
        if row["status"] == "reverted":
            print(f"Import {batch_id} was undone; Clear keeps no report of it.", file=sys.stderr)
        elif row["status"] == "complete":
            print(
                f"Import {batch_id} is complete, but its report could not be made.",
                file=sys.stderr,
            )
        else:
            print(f"Import {batch_id} has not finished; it has no report yet.", file=sys.stderr)
        return 1
    print(row["report"], end="" if row["report"].endswith("\n") else "\n")
    return 0


def _import_revert(batch_id: str, yes: bool) -> int:
    from datetime import UTC, datetime

    from clear.artifacts import ArtifactStore
    from clear.audit import AuditLog
    from clear.db import check_filesystem
    from clear.imports.revert import ImportRunning, NoSuchImport, RevertRefused, revert_batch
    from clear.imports.run import OWNER, open_store
    from clear.stores import artifact_root

    cfg = load_config()
    for store in (Store.HOLDINGS, Store.AUDIT):
        check_filesystem(db_path(cfg, store).parent, mounts_file=MOUNTS)
    holdings = open_store(cfg, Store.HOLDINGS)
    try:
        audit = open_store(cfg, Store.AUDIT)
        try:
            row = holdings.execute(
                "SELECT * FROM import_batch WHERE id = ?", (batch_id,)
            ).fetchone()
            if row is None:
                raise _Refused(f"There is no import {batch_id}.")
            print(_batch_line(row, cfg.timezone))
            if row["status"] == "reverted":
                print("This import is already undone.")
                return 0
            if not yes and not _confirm("Undo it? Type yes: "):
                print("Nothing was changed.")
                return 2
            try:
                r = revert_batch(
                    holdings,
                    ArtifactStore(artifact_root(cfg, Store.HOLDINGS)),
                    AuditLog(audit, "import"),
                    batch_id=batch_id,
                    actor=OWNER,
                    now=datetime.now(UTC),
                )
            except (NoSuchImport, ImportRunning, RevertRefused) as err:
                raise _Refused(f"{err} Nothing was changed.") from err
        finally:
            audit.close()
    finally:
        holdings.close()
    print(
        f"Undone: {_count(r.items_removed, 'item')} and {_count(r.artifacts_removed, 'file')} "
        "removed."
    )
    return 0


def _import(args: argparse.Namespace) -> int:
    import sqlite3

    from clear.db import StoreBusy, is_busy
    from clear.imports.revert import ImportRunning
    from clear.imports.run import ImportRefused

    try:
        if args.action == "estimate":
            return _import_estimate(_groups(args.only))
        if args.action == "run":
            return _import_run(args.name, args.layer, _groups(args.only), args.yes)
        if args.action == "list":
            return _import_list()
        if args.action == "report":
            return _import_report(args.batch)
        return _import_revert(args.batch, args.yes)
    except (_Refused, ImportRefused, SchemaMismatch, UnsafeFilesystem) as err:
        print(" ".join(str(err).split()), file=sys.stderr)
        return 2
    except ImportRunning as err:  # e.g. from the recovery a run starts with
        print(" ".join(str(err).split()), file=sys.stderr)
        return 1
    except sqlite3.OperationalError as err:
        busy = isinstance(err, StoreBusy) or is_busy(err)
        said = "Clear's database is busy; try again in a minute." if busy else None
        print(said or f"The import command failed: {type(err).__name__}.", file=sys.stderr)
        return 1
    except Exception as err:
        # The class only: a message may hold a path, and this line may be pasted somewhere.
        print(f"The import command failed: {type(err).__name__}.", file=sys.stderr)
        return 1


def _import_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    imp = sub.add_parser("import", help="bring in a folder (run through the import service)")
    actions = imp.add_subparsers(dest="action", required=True)
    only_help = "comma-separated groups: " + ", ".join(GROUP_ORDER) + " (default: all five)"
    est = actions.add_parser("estimate", help="count, size and time an import; writes nothing")
    est.add_argument("--only", help=only_help)
    run = actions.add_parser("run", help="import the folder as one batch")
    run.add_argument("--name", required=True, help="a name for this batch")
    run.add_argument("--layer", help="own (you wrote it) or external (someone else did)")
    run.add_argument("--only", help=only_help)
    run.add_argument("--yes", action="store_true", help="do not ask before importing")
    actions.add_parser("list", help="the imports, newest first")
    rep = actions.add_parser("report", help="print an import's report")
    rep.add_argument("batch", help="the import's id (from 'import list')")
    rev = actions.add_parser("revert", help="undo an import as a unit")
    rev.add_argument("batch", help="the import's id (from 'import list')")
    rev.add_argument("--yes", action="store_true", help="do not ask before undoing")


# ----- interpret and settings (Phase 3) ------------------------------------------------------
# Thin wrappers over the functions the contract routes use, for the owner until Phase 6.
# `estimate` and `try` run in the worker's container (it alone holds the keys and the files);
# `queue`, `show` and `settings` in the api's. Output names counts, settings and fixed
# sentences; `show` and `try` print interpretations, which are the owner's to see.

SECRETS = Path("/run/secrets")
OWNER_ACTOR = "owner"
SERVICE_API = "api"
SERVICE_WORKER = "worker"

# For `interpret try`: what each made-up sample file is, by its extension.
_TRY_TYPES = {
    ".txt": "text/plain",
    ".md": "text/plain",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
}
_PLAN_WORDS = {
    "derive_text": "notes and other text",
    "pdf": "PDFs",
    "docx": "Word files",
    "read_image": "photos",
    "transcribe": "voice notes",
    "nothing": "nothing to read",
}


def _transport() -> Any:
    """The HTTP transport for `interpret try`; None is the real one. Tests replace this."""
    return None


def _store(cfg: Config, store: Store, *, readonly: bool = False) -> sqlite3.Connection:
    from clear.migrate import require_schema

    path = db_path(cfg, store)
    if not path.exists():
        raise SchemaMismatch(f"Clear has no {store.value} store yet: start the api first.")
    conn = open_db(path, readonly=readonly)
    try:
        require_schema(conn, store)
    except BaseException:
        conn.close()
        raise
    return conn


def _usd(value: float) -> str:
    return f"${value:,.2f}"


def _interpret_estimate(
    held: bool, batch: str | None, failed: bool = False, actions: bool = False
) -> int:
    from clear.artifacts import ArtifactStore
    from clear.interpret.estimate import estimate
    from clear.stores import artifact_root

    if batch is not None and not held:
        raise _Refused("A batch is estimated among the held items: give --held with --batch.")
    if failed and (held or batch is not None):
        raise _Refused("--failed stands alone: do not give it with --held or --batch.")
    if actions and (held or failed or batch is not None):
        raise _Refused("--actions stands alone: do not give it with --held, --failed or --batch.")
    cfg = load_config()
    holdings = _store(cfg, Store.HOLDINGS, readonly=True)
    try:
        ops = _store(cfg, Store.OPS, readonly=True)
        try:
            artifacts = ArtifactStore(artifact_root(cfg, Store.HOLDINGS), readonly=True)
            e = estimate(
                holdings, artifacts, ops, held=held, batch_id=batch, failed=failed, actions=actions
            )
        finally:
            ops.close()
    finally:
        holdings.close()
    which = "held" if held else "waiting"
    if failed:
        which = "failed or rejected, to be read again"
    if actions:
        which = "with a promise or a date, to have their next actions proposed"
    if batch is not None:
        which += f" in import {batch}"
    print(f"{_count(e.items, 'item')} {which}:")
    for plan, words in _PLAN_WORDS.items():
        if plan in e.by_plan:
            print(f"  {words}: {e.by_plan[plan]}")
    print(f"  Characters of text read by code: {e.characters:,}")
    print(f"  PDF pages: {e.pdf_pages:,}, of them scanned: {e.scanned_pages:,}")
    print(f"  Photos: {e.images:,}. Audio: {_mb(e.audio_bytes)}")
    if e.not_readable:
        print(f"  Not readable or too large to send: {_count(e.not_readable, 'item')}")
    if failed:
        print(
            f"Left out: {_count(e.left_out_too_long, 'long scan')}, too long to read in one call "
            "(ids with interpret queue --failed)."
        )
        print(
            "  Items that failed for their file (its type, its size or damage) fail again at "
            "once; nothing is sent for them."
        )
    if actions:
        print(
            "  Each is derived again from its text or its readings: no photo, recording or "
            "scan is sent again."
        )
        print(
            "  Not counted: new meaning entries in the search index for the facts that change, "
            "a fraction of a cent at the embedding model's price."
        )
    print(f"Model calls: about {e.calls:,}")
    print(f"Cost: between {_usd(e.usd_low)} and {_usd(e.usd_high)} (deliberately high)")
    for note in e.unpriced:
        print(f"  Not priced: {note}")
    print("Nothing was sent.")
    return 0


def _try_result(point: str, reply: Any, body: dict[str, Any]) -> None:
    print(
        json.dumps(
            {
                "point": point,
                "model": reply.model,
                "provider": reply.provider,
                "cost_usd": reply.cost_usd,
                "seconds": round(reply.seconds, 2),
                **body,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def _interpret_try(point: str, file: str) -> int:
    from datetime import UTC, datetime

    from clear.audit import AuditLog
    from clear.interpret.apply import Rejected, check
    from clear.interpret.openrouter import ModelError, OpenRouter
    from clear.interpret.points import (
        DERIVE_CHUNK_CHARS,
        BadProposal,
        audio_format,
        derive,
        read_image,
        read_scan,
        transcribe,
    )
    from clear.interpret.readers import NotReadable, pdf_text
    from clear.interpret.settings import load_settings

    path = Path(file)
    media_type = _TRY_TYPES.get(path.suffix.lower())
    wanted = {
        "derive": ("text/",),
        "read": ("image/", "application/pdf"),
        "transcribe": ("audio/",),
    }[point]
    if media_type is None or not media_type.startswith(wanted):
        raise _Refused(
            f"The {point} point cannot take {path.name or 'that'}. Nothing was sent. It takes: "
            + ", ".join(sorted(e for e, t in _TRY_TYPES.items() if t.startswith(wanted)))
        )
    if not path.is_file():
        raise _Refused(f"There is no file {path}. Nothing was sent.")
    cfg = load_config()
    ops = _store(cfg, Store.OPS)
    try:
        audit_conn = _store(cfg, Store.AUDIT)
        try:
            s = load_settings(ops)
            or_ = OpenRouter(
                cfg,
                ops,
                AuditLog(audit_conn, SERVICE_WORKER),
                s,
                transport=_transport(),
                secrets=SECRETS,
            )
            try:
                if point == "derive":
                    text = path.read_text(encoding="utf-8")
                    if not text.strip() or len(text) > DERIVE_CHUNK_CHARS:
                        raise _Refused(
                            f"A sample for derive holds 1 to {DERIVE_CHUNK_CHARS:,} characters. "
                            "Nothing was sent."
                        )
                    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                    try:
                        p, reply = derive(
                            or_, item_id=None, digest=None, text=text, captured_at=now, chunk=0
                        )
                    except BadProposal as e:
                        _try_result(point, e.reply, {"check": e.reason, "reply": e.reply.data})
                        return 0
                    try:
                        checked = check(p, source=text, offset=0)
                        left_out = checked.reason
                        if left_out is None:
                            verdict = "every operation passes the code's rules"
                        elif checked.nothing_left:  # as the worker would: rejected (0.3.2)
                            verdict = f"rejected: {left_out}"
                        else:
                            verdict = f"applied without what was left out: {left_out}"
                    except Rejected as e:
                        verdict = f"rejected: {e.reason}"
                    _try_result(
                        point, reply, {"check": verdict, "reply": p.model_dump(mode="json")}
                    )
                    return 0
                data = path.read_bytes()
                if point == "transcribe":
                    out, reply = transcribe(
                        or_,
                        item_id=None,
                        digest=None,
                        audio=data,
                        audio_format=audio_format(media_type),
                    )
                elif media_type == "application/pdf":
                    pages = pdf_text(path).pages
                    out, reply = read_scan(or_, item_id=None, digest=None, pdf=data, pages=pages)
                else:
                    out, reply = read_image(
                        or_, item_id=None, digest=None, data=data, media_type=media_type
                    )
                _try_result(point, reply, {"reply": out.model_dump(mode="json")})
                return 0
            except NotReadable as e:
                raise _Refused(f"{e.reason}. Nothing was sent.") from None
            except ModelError as e:
                print(f"The {point} call did not succeed: {e}", file=sys.stderr)
                return 1
            finally:
                or_.close()
        finally:
            audit_conn.close()
    finally:
        ops.close()


def _api_stores(cfg: Config) -> dict[Store, sqlite3.Connection]:
    conns: dict[Store, sqlite3.Connection] = {}
    try:
        for store in (Store.HOLDINGS, Store.LOCKED, Store.AUDIT, Store.OPS):
            conns[store] = _store(cfg, store)
    except BaseException:
        for c in conns.values():
            c.close()
        raise
    return conns


def _interpret_queue(
    all_held: bool, batch: str | None, failed: bool = False, actions: bool = False
) -> int:
    from clear.audit import AuditLog
    from clear.interpret.queue import queue_failed, queue_for_actions, queue_held, select_failed
    from clear.interpret.settings import load_settings

    if [all_held, batch is not None, failed, actions].count(True) != 1:
        raise _Refused(
            "Say --all (every held item), --batch ID (one import's held items), "
            "--failed (the items that failed or were rejected) or --actions (the items with a "
            "promise or a date, to have their next actions proposed)."
        )
    conns = _api_stores(load_config())
    try:
        AuditLog(conns[Store.AUDIT], SERVICE_API).append(
            actor=OWNER_ACTOR, purpose="owner", op="interpret.queue"
        )
        if failed:
            s = load_settings(conns[Store.OPS])
            left_out = select_failed(conns[Store.HOLDINGS], s).skipped_at_largest_budget
            n = queue_failed(conns[Store.HOLDINGS], s)
        elif actions:
            n = queue_for_actions(conns[Store.HOLDINGS], load_settings(conns[Store.OPS]))
        else:
            n = queue_held(conns[Store.HOLDINGS], batch_id=batch, all_held=all_held)
    finally:
        for c in conns.values():
            c.close()
    if actions:
        print(
            f"Queued {_count(n, 'item')} with a promise or a date to have their next actions "
            "proposed, newest first. Nothing is read again."
        )
        return 0
    if failed:
        print(f"Queued {_count(n, 'failed or rejected item')} to be read again, newest first.")
        print(
            f"{_count(len(left_out), 'long scan')} left out: too long to read in one call, "
            "so sending again cannot help."
            + (" Reinterpret one by hand if you want to; ids:" if left_out else "")
        )
        for item_id in left_out:
            print(f"  {item_id}")
        return 0
    print(f"Queued {_count(n, 'held item')} to be read, newest first.")
    return 0


def _interpret_show(item_id: str) -> int:
    from clear.audit import AuditLog
    from clear.interpret import overview

    conns = _api_stores(load_config())
    try:
        # The attempt is recorded before the read, found or not (Task 9 M3).
        AuditLog(conns[Store.AUDIT], SERVICE_API).append(
            actor=OWNER_ACTOR, purpose="view", op="interpret.read", item_id=item_id
        )
        locked = (
            conns[Store.LOCKED].execute("SELECT 1 FROM item WHERE id = ?", (item_id,)).fetchone()
        )
        if locked is not None:
            shown: dict[str, Any] | None = overview.locked_view(item_id)
        else:
            shown = overview.item_interpretation(conns[Store.HOLDINGS], item_id)
    finally:
        for c in conns.values():
            c.close()
    if shown is None:
        raise _Refused(f"There is no item {item_id}.")
    print(json.dumps(shown, ensure_ascii=False, indent=2))
    return 0


def _settings_doc(ops: sqlite3.Connection) -> dict[str, Any]:
    from clear.api.schemas import InterpretSettingsOut
    from clear.help.route import help_route
    from clear.interpret.settings import load_settings

    s = InterpretSettingsOut.of(load_settings(ops)).model_dump(mode="json")
    route = help_route(ops)
    return {
        "interpret": s,
        "help": {
            "route": None
            if route is None
            else {
                "contacts": [{"label": c.label, "number": c.number} for c in route.contacts],
                "reviewed_on": route.reviewed_on,
                "stale": route.stale,
            }
        },
    }


def _settings_show() -> int:
    cfg = load_config()
    ops = _store(cfg, Store.OPS, readonly=True)
    try:
        doc = _settings_doc(ops)
    finally:
        ops.close()
    print(json.dumps(doc, ensure_ascii=False, indent=2))
    return 0


def _value(text: str) -> Any:
    """A JSON value, or the text itself: `10` is a number, `false` a boolean, `null` nothing,
    and `google/gemini-4-hydrogen` a string."""
    try:
        return json.loads(text)
    except ValueError:
        return text


_SETTABLE = (
    "interpret.points.<point>.<field>, interpret.policy[.<field>], interpret.cap_usd, "
    "interpret.layers, interpret.points, help.route"
)


def _settings_set(key: str, raw: str) -> int:
    from pydantic import ValidationError

    from clear.api.schemas import InterpretSettingsIn
    from clear.audit import AuditLog
    from clear.help.route import Contact, save_help_route
    from clear.interpret.queue import try_waiting_now
    from clear.interpret.settings import save_settings

    value = _value(raw)
    parts = key.split(".")
    conns = _api_stores(load_config())
    try:
        ops = conns[Store.OPS]
        audit = AuditLog(conns[Store.AUDIT], SERVICE_API)
        if key == "help.route":
            if not isinstance(value, dict) or set(value) != {"contacts", "reviewed_on"}:
                raise _Refused(
                    'help.route is {"contacts": [{"label": ..., "number": ...}], '
                    '"reviewed_on": "YYYY-MM-DD"}. Nothing was changed.'
                )
            contacts = value["contacts"]
            if not isinstance(contacts, list) or not all(
                isinstance(c, dict) and set(c) == {"label", "number"} for c in contacts
            ):
                raise _Refused(
                    'Each contact is {"label": ..., "number": ...}. Nothing was changed.'
                )
            audit.append(actor=OWNER_ACTOR, purpose="owner", op="settings.change")
            try:
                save_help_route(
                    ops,
                    tuple(Contact(label=c["label"], number=c["number"]) for c in contacts),
                    value["reviewed_on"],
                )
            except ValueError as e:
                raise _Refused(f"Nothing was changed: {e}.") from None
            print("Saved the route to help.")
            return 0
        doc = _settings_doc(ops)["interpret"]
        interpret_from = doc.pop("interpret_from")
        doc.pop("damaged")
        if parts[0] != "interpret" or len(parts) < 2 or parts[1] not in doc or len(parts) > 4:
            raise _Refused(
                f"Unknown setting {key}. The settings are: {_SETTABLE}. Nothing was changed."
            )
        target: Any = doc
        for name in parts[1:-1]:
            if not isinstance(target, dict) or name not in target:
                raise _Refused(f"Unknown setting {key}. Nothing was changed.")
            target = target[name]
        if not isinstance(target, dict) or (len(parts) > 2 and parts[-1] not in target):
            raise _Refused(f"Unknown setting {key}. Nothing was changed.")
        target[parts[-1]] = value
        try:
            s = InterpretSettingsIn.model_validate(doc).to_settings(interpret_from)
        except ValidationError as e:
            where = ".".join(str(p) for p in e.errors(include_url=False)[0]["loc"])
            raise _Refused(f"Nothing was changed: interpret.{where} is not valid.") from None
        audit.append(actor=OWNER_ACTOR, purpose="owner", op="settings.change")
        try:
            save_settings(ops, s)
        except ValueError as e:
            raise _Refused(f"Nothing was changed: {e}.") from None
        try_waiting_now(conns[Store.HOLDINGS])
    finally:
        for c in conns.values():
            c.close()
    print(f"Saved {key}.")
    return 0


def _interpret(args: argparse.Namespace) -> int:
    import sqlite3

    from clear.db import StoreBusy, is_busy

    try:
        if args.command == "settings":
            if args.action == "show":
                return _settings_show()
            return _settings_set(args.key, args.value)
        if args.action == "estimate":
            return _interpret_estimate(args.held, args.batch, args.failed, args.actions)
        if args.action == "try":
            return _interpret_try(args.point, args.file)
        if args.action == "queue":
            return _interpret_queue(args.all, args.batch, args.failed, args.actions)
        return _interpret_show(args.item)
    except (_Refused, SchemaMismatch, UnsafeFilesystem) as err:
        print(" ".join(str(err).split()), file=sys.stderr)
        return 2
    except sqlite3.OperationalError as err:
        busy = isinstance(err, StoreBusy) or is_busy(err)
        said = "Clear's database is busy; try again in a minute." if busy else None
        print(said or f"The {args.command} command failed: {type(err).__name__}.", file=sys.stderr)
        return 1
    except Exception as err:
        # The class only: a message may hold content, and this line may be pasted somewhere.
        print(f"The {args.command} command failed: {type(err).__name__}.", file=sys.stderr)
        return 1


def _interpret_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    it = sub.add_parser("interpret", help="see and steer interpretation (Phase 3)")
    actions = it.add_subparsers(dest="action", required=True)
    est = actions.add_parser(
        "estimate", help="(worker) count and price what would be read; sends nothing"
    )
    est.add_argument("--held", action="store_true", help="the held items instead of waiting ones")
    est.add_argument("--batch", help="with --held: only the held items of this import")
    est.add_argument(
        "--failed", action="store_true", help="the items that failed or were rejected instead"
    )
    est.add_argument(
        "--actions",
        action="store_true",
        help="the items with a promise or a date whose next actions are not proposed yet",
    )
    tr = actions.add_parser(
        "try", help="(worker) run one point on a made-up sample file; metered, stores nothing"
    )
    tr.add_argument("--point", required=True, choices=["derive", "read", "transcribe"])
    tr.add_argument("--file", required=True, help="a made-up sample inside the container")
    q = actions.add_parser(
        "queue",
        help="(api) let items be read: --all or --batch ID (held), --failed, or --actions",
    )
    q.add_argument("--all", action="store_true", help="every held item")
    q.add_argument("--batch", help="the held items of one import (from 'import list')")
    q.add_argument("--failed", action="store_true", help="items that failed or were rejected")
    q.add_argument(
        "--actions",
        action="store_true",
        help="items with a promise or a date, derived again to propose their next actions",
    )
    sh = actions.add_parser("show", help="(api) print an item's interpretation")
    sh.add_argument("item", help="the item's id")
    st = sub.add_parser("settings", help="(api) show or change the interpretation settings")
    st_actions = st.add_subparsers(dest="action", required=True)
    st_actions.add_parser("show", help="print every setting")
    sset = st_actions.add_parser("set", help="change one setting, checked before it is saved")
    sset.add_argument("key", help=_SETTABLE)
    sset.add_argument("value", help="a JSON value, or plain text for a model name")


# --- the search index (Phase 4, worker) -------------------------------------------------------

REBUILD_ASK_USD = 0.05  # above this top estimate, `index rebuild` needs --yes
_STATES = {
    "up_to_date": "up to date",
    "catching_up": "catching up",
    "meaning_held": "words ready; meaning entries for older items wait for you "
    "(index queue --held)",
    "words_only": "words only",
}


def _index_store(cfg: Config, *, readonly: bool) -> sqlite3.Connection:
    from clear.search import vectors

    if not db_path(cfg, Store.INDEX).exists():
        raise _Refused("Clear has no search index yet: start the worker first.")
    conn = _store(cfg, Store.INDEX, readonly=readonly)
    if not readonly:
        vectors.load(conn)
        vectors.ensure_table(conn)
    return conn


def _print_vector_estimate(label: str, e: Any) -> None:
    print(f"{label}: {_count(e.passages, 'passage')}, {e.chars:,} characters")
    if e.unpriced:
        print("  Cost: not priced (the embedding model has no listed price yet)")
    else:
        print(f"  Cost: between ${e.usd_low:,.4f} and ${e.usd_high:,.4f} (deliberately high)")


def _index_status() -> int:
    from clear.interpret.settings import load_settings
    from clear.search.estimate import estimate_question
    from clear.search.indexer import index_status

    cfg = load_config()
    index = _index_store(cfg, readonly=True)
    try:
        holdings = _store(cfg, Store.HOLDINGS, readonly=True)
        try:
            try:
                ops_ro = _store(cfg, Store.OPS, readonly=True)
                try:
                    model: str | None = load_settings(ops_ro).points["embed"].model
                finally:
                    ops_ro.close()
            except RuntimeError:
                model = None
            st = index_status(index, holdings, embed_model=model)
            counts = dict(
                index.execute("SELECT vector, count(*) FROM passage GROUP BY vector").fetchall()
            )
            items = index.execute("SELECT count(*), coalesce(sum(live), 0) FROM indexed_item")
            indexed, live = items.fetchone()
        finally:
            holdings.close()
        ops = _store(cfg, Store.OPS, readonly=True)
        try:
            low, high = estimate_question(ops)
        finally:
            ops.close()
    finally:
        index.close()
    print(f"Search index: {_STATES[st.state]}" + (f" ({st.reason})" if st.reason else ""))
    print(f"  Items indexed: {indexed:,}, of them in the working set: {live:,}")
    print(f"  Passages: {sum(counts.values()):,}")
    for state, words in (
        ("done", "with a meaning entry"),
        ("wanted", "waiting for a meaning entry"),
        ("held", "held until you say yes"),
        ("skipped", "never sent (a sign of risk)"),
    ):
        if counts.get(state):
            print(f"    {words}: {counts[state]:,}")
    if high:
        print(f"  A question costs between ${low:,.4f} and ${high:,.4f}")
    return 0


def _index_estimate(held: bool) -> int:
    from clear.search.estimate import estimate_vectors

    cfg = load_config()
    index = _index_store(cfg, readonly=True)
    try:
        holdings = _store(cfg, Store.HOLDINGS, readonly=True)
        ops = _store(cfg, Store.OPS, readonly=True)
        try:
            e = estimate_vectors(index, holdings, ops, held=held)
        finally:
            ops.close()
            holdings.close()
    finally:
        index.close()
    label = "Meaning entries held until you say yes" if held else "All meaning entries"
    _print_vector_estimate(label, e)
    print("Nothing was sent.")
    return 0


def _index_queue() -> int:
    from clear.search.indexer import queue_held_vectors

    cfg = load_config()
    index = _index_store(cfg, readonly=False)
    try:
        n = queue_held_vectors(index)
    finally:
        index.close()
    print(f"Queued {_count(n, 'passage')} for meaning entries; the worker makes them next.")
    return 0


def _index_rebuild(yes: bool) -> int:
    from clear.search.estimate import estimate_vectors
    from clear.search.indexer import rebuild

    cfg = load_config()
    index = _index_store(cfg, readonly=False)
    try:
        holdings = _store(cfg, Store.HOLDINGS, readonly=True)
        ops = _store(cfg, Store.OPS, readonly=True)
        try:
            e = estimate_vectors(index, holdings, ops, held=False)
        finally:
            ops.close()
            holdings.close()
        _print_vector_estimate("Meaning entries to make again", e)
        if e.usd_high > REBUILD_ASK_USD and not yes:
            raise _Refused(
                f"That could cost more than ${REBUILD_ASK_USD:.2f}: run it again with --yes "
                "to rebuild. Nothing was changed."
            )
        rebuild(index)
    finally:
        index.close()
    print("The search index was emptied; the worker builds it again from your items.")
    return 0


def _index(args: argparse.Namespace) -> int:
    import sqlite3

    from clear.db import StoreBusy, is_busy

    try:
        if args.action == "status":
            return _index_status()
        if args.action == "estimate":
            return _index_estimate(args.held)
        if args.action == "queue":
            return _index_queue()
        return _index_rebuild(args.yes)
    except (_Refused, SchemaMismatch, UnsafeFilesystem) as err:
        print(" ".join(str(err).split()), file=sys.stderr)
        return 2
    except sqlite3.OperationalError as err:
        busy = isinstance(err, StoreBusy) or is_busy(err)
        said = "Clear's database is busy; try again in a minute." if busy else None
        print(said or f"The index command failed: {type(err).__name__}.", file=sys.stderr)
        return 1
    except Exception as err:
        print(f"The index command failed: {type(err).__name__}.", file=sys.stderr)
        return 1


def _index_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    ix = sub.add_parser("index", help="(worker) see and steer the search index (Phase 4)")
    actions = ix.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="how far the index is, and what a question costs")
    est = actions.add_parser("estimate", help="count and price meaning entries; sends nothing")
    est.add_argument("--held", action="store_true", help="those held until you say yes")
    q = actions.add_parser("queue", help="make meaning entries for the held items (--held)")
    q.add_argument("--held", action="store_true", required=True, help="every held passage")
    rb = actions.add_parser("rebuild", help="empty the index; the worker builds it again")
    rb.add_argument("--yes", action="store_true", help="go ahead when it costs over $0.05")


def _actions_status() -> int:
    from clear.actions.gate import gate_status
    from clear.runs import last_run

    cfg = load_config()
    holdings = _store(cfg, Store.HOLDINGS, readonly=True)
    try:
        ops = _store(cfg, Store.OPS, readonly=True)
        try:
            state = gate_status(holdings, ops)
            run = last_run(ops, "worker", "actions")
        finally:
            ops.close()
    finally:
        holdings.close()
    # Words only: no count of actions or items anywhere (FR-20.34).
    print("Actions: " + ("up to date" if state == "up_to_date" else "catching up"))
    if run is not None:
        print(f"  Last gate run: {run['started_at']}")
    return 0


def _actions_recheck() -> int:
    from datetime import UTC, datetime

    from clear.actions.gate import recheck_all
    from clear.audit import AuditLog

    cfg = load_config()
    holdings = _store(cfg, Store.HOLDINGS)
    try:
        ops = _store(cfg, Store.OPS)
        try:
            audit_conn = _store(cfg, Store.AUDIT)
            try:
                recheck_all(
                    holdings,
                    ops,
                    AuditLog(audit_conn, "worker"),
                    datetime.now(UTC),
                    cfg.timezone,
                )
            finally:
                audit_conn.close()
        finally:
            ops.close()
    finally:
        holdings.close()
    print("Every action was checked again against what its items now say.")
    return 0


def _actions(args: argparse.Namespace) -> int:
    import sqlite3

    from clear.db import StoreBusy, is_busy

    try:
        if args.action == "status":
            return _actions_status()
        return _actions_recheck()
    except (_Refused, SchemaMismatch, UnsafeFilesystem) as err:
        print(" ".join(str(err).split()), file=sys.stderr)
        return 2
    except sqlite3.OperationalError as err:
        busy = isinstance(err, StoreBusy) or is_busy(err)
        said = "Clear's database is busy; try again in a minute." if busy else None
        print(said or f"The actions command failed: {type(err).__name__}.", file=sys.stderr)
        return 1
    except Exception as err:
        print(f"The actions command failed: {type(err).__name__}.", file=sys.stderr)
        return 1


def _actions_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    ac = sub.add_parser("actions", help="(worker) see and steer the action gate (Phase 5)")
    actions = ac.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="whether the gate is up to date, and its last run")
    actions.add_parser("recheck", help="check every action again now (the worker does it daily)")


def _push_new_key() -> int:
    """A new push key in PEM on standard output, for redirecting into the secret file:
    docker compose run --rm --no-deps -T worker push new-key > secrets/push_key.pem
    (the worker's entrypoint is already `python -m clear`). Refused when standard output is a
    terminal, so the key is never shown."""
    from clear.remind import vapid

    if sys.stdout.isatty():
        print(
            "This prints a new push key, which must never be shown. Send it into the key file "
            "with a redirect: docker compose run --rm --no-deps -T worker push new-key > "
            "secrets/push_key.pem (in Windows PowerShell, pipe it to Set-Content -Encoding ascii "
            "instead; see docs/install.md)",
            file=sys.stderr,
        )
        return 2
    sys.stdout.write(vapid.new_key_pem().decode("ascii"))
    sys.stdout.flush()
    return 0


def _push_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    pu = sub.add_parser("push", help="the daily phone reminder's push key (Phase 5)")
    actions = pu.add_subparsers(dest="action", required=True)
    actions.add_parser(
        "new-key", help="print a new push key, for redirecting into secrets/push_key.pem"
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="clear")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("version", help="print the version")
    sub.add_parser("set-passphrase", help="set the sign-in passphrase (prompts twice)")
    sub.add_parser("api", help="serve contract v1 on port 8000")
    sub.add_parser("openapi", help="print the published contract (engine/openapi.json)")
    sub.add_parser("worker", help="run the worker loop")
    sub.add_parser("connector-gmail", help="run the Gmail connector loop")
    sub.add_parser("backup", help="run the nightly backup service")
    sub.add_parser("backup-now", help="make one backup now")
    sub.add_parser("restore-drill", help="check that the newest backup reads back whole")
    restore_cmd = sub.add_parser("restore", help="restore a backup into an empty data folder")
    restore_cmd.add_argument("--set", dest="set_name", help="the set to restore (default: newest)")
    _import_parser(sub)
    _interpret_parser(sub)
    _index_parser(sub)
    _actions_parser(sub)
    _push_parser(sub)
    args = parser.parse_args(argv)
    if args.command == "version":
        print(__version__)
    elif args.command == "set-passphrase":
        return _set_passphrase()
    elif args.command == "api":
        return _api()
    elif args.command == "worker":
        return _worker()
    elif args.command == "connector-gmail":
        return _connector_gmail()
    elif args.command == "backup":
        return _backup_service()
    elif args.command == "backup-now":
        return _backup_now()
    elif args.command == "restore-drill":
        return _restore_drill()
    elif args.command == "restore":
        return _restore(args.set_name)
    elif args.command == "openapi":
        return _openapi()
    elif args.command == "import":
        return _import(args)
    elif args.command in ("interpret", "settings"):
        return _interpret(args)
    elif args.command == "index":
        return _index(args)
    elif args.command == "actions":
        return _actions(args)
    elif args.command == "push":
        return _push_new_key()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
