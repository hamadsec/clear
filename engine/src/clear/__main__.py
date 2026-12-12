import argparse
import sys

from clear import __version__


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="clear")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("version", help="print the version")
    parser.parse_args(argv)
    print(__version__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
