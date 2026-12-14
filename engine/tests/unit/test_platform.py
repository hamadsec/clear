import sqlite3
import uuid

import pytest

from clear.__main__ import main


def test_sqlite_is_new_enough_and_has_fts5() -> None:
    assert sqlite3.sqlite_version_info >= (3, 45, 0)
    opts = {r[0] for r in sqlite3.connect(":memory:").execute("pragma compile_options")}
    assert "ENABLE_FTS5" in opts


def test_strict_tables_and_uuid7_exist() -> None:
    sqlite3.connect(":memory:").execute("create table t(a text) strict")
    assert uuid.uuid7().version == 7


def test_version_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["version"]) == 0 and capsys.readouterr().out.strip() == "0.2.0"


def test_unknown_subcommand_exits_nonzero() -> None:
    with pytest.raises(SystemExit) as exc:
        main(["nope"])
    assert exc.value.code != 0
