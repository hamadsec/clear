import argparse
import getpass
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


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="clear")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("version", help="print the version")
    sub.add_parser("set-passphrase", help="set the sign-in passphrase (prompts twice)")
    args = parser.parse_args(argv)
    if args.command == "version":
        print(__version__)
    elif args.command == "set-passphrase":
        return _set_passphrase()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
