import argparse
import getpass
import json
import sys

from clear import __version__
from clear.auth import WeakPassphrase, set_passphrase
from clear.config import load_config
from clear.db import open_db
from clear.migrate import migrate
from clear.stores import Store, db_path


def _set_passphrase() -> int:
    cfg = load_config()
    conn = open_db(db_path(cfg, Store.OPS))
    try:
        migrate(conn, Store.OPS)
        first = getpass.getpass("New passphrase: ")
        if first != getpass.getpass("Again: "):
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


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="clear")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("version", help="print the version")
    sub.add_parser("set-passphrase", help="set the sign-in passphrase (prompts twice)")
    sub.add_parser("api", help="serve contract v1 on port 8000")
    sub.add_parser("openapi", help="print the published contract (engine/openapi.json)")
    args = parser.parse_args(argv)
    if args.command == "version":
        print(__version__)
    elif args.command == "set-passphrase":
        return _set_passphrase()
    elif args.command == "api":
        return _api()
    elif args.command == "openapi":
        return _openapi()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
