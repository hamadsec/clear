import argparse
import getpass
import json
import os
import signal
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from clear import __version__
from clear.auth import WeakPassphrase, set_passphrase
from clear.config import Config, load_config
from clear.db import UnsafeFilesystem, open_db
from clear.migrate import SchemaMismatch, migrate
from clear.stores import Store, db_path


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
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
