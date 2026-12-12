import getpass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from clear import __main__ as cli
from clear.auth import (
    NotSetUp,
    TooManyAttempts,
    WeakPassphrase,
    WrongPassphrase,
    is_set_up,
    resolve_session,
    session_expires_at,
    set_passphrase,
    sign_in,
    sign_out,
)
from clear.config import Config
from clear.db import open_db
from clear.layers import Actor
from clear.migrate import migrate
from clear.stores import Store, db_path

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
GOOD = "correct horse battery"


@pytest.fixture
def conn(tmp_path: Path):  # type: ignore[no-untyped-def]
    c = open_db(tmp_path / "ops.db")
    migrate(c, Store.OPS)
    return c


def test_sign_in_round_trip(conn) -> None:  # type: ignore[no-untyped-def]
    set_passphrase(conn, GOOD)
    t = sign_in(conn, GOOD, NOW)
    assert resolve_session(conn, t, NOW) == Actor("owner", "owner")
    assert session_expires_at(conn, t) == "2027-01-09T12:00:00.000000Z"
    sign_out(conn, t)
    assert resolve_session(conn, t, NOW) is None


def test_token_is_not_stored(conn) -> None:  # type: ignore[no-untyped-def]
    set_passphrase(conn, GOOD)
    t = sign_in(conn, GOOD, NOW)
    for row in conn.execute("SELECT * FROM session"):
        assert t not in tuple(row)
    assert t not in conn.execute("SELECT value FROM setting").fetchone()["value"]


def test_wrong_passphrase(conn) -> None:  # type: ignore[no-untyped-def]
    set_passphrase(conn, GOOD)
    with pytest.raises(WrongPassphrase):
        sign_in(conn, "nope", NOW)
    assert resolve_session(conn, "garbage", NOW) is None
    assert resolve_session(conn, "", NOW) is None


def test_session_expires(conn) -> None:  # type: ignore[no-untyped-def]
    set_passphrase(conn, GOOD)
    t = sign_in(conn, GOOD, NOW)
    assert resolve_session(conn, t, NOW + timedelta(days=30) - timedelta(seconds=1))
    assert resolve_session(conn, t, NOW + timedelta(days=30)) is None
    assert resolve_session(conn, t, NOW + timedelta(days=30, seconds=1)) is None


def test_lockout_after_five_failures(conn) -> None:  # type: ignore[no-untyped-def]
    set_passphrase(conn, GOOD)
    for _ in range(5):
        with pytest.raises(WrongPassphrase):
            sign_in(conn, "nope", NOW)
    with pytest.raises(TooManyAttempts) as info:
        sign_in(conn, GOOD, NOW)
    assert info.value.retry_after_seconds == 900
    with pytest.raises(TooManyAttempts) as later:
        sign_in(conn, GOOD, NOW + timedelta(minutes=10))
    assert later.value.retry_after_seconds == 300
    assert sign_in(conn, GOOD, NOW + timedelta(minutes=15, seconds=1))


def test_lockout_attempt_is_not_recorded(conn) -> None:  # type: ignore[no-untyped-def]
    set_passphrase(conn, GOOD)
    for _ in range(5):
        with pytest.raises(WrongPassphrase):
            sign_in(conn, "nope", NOW)
    with pytest.raises(TooManyAttempts):
        sign_in(conn, "nope", NOW + timedelta(minutes=1))
    assert conn.execute("SELECT count(*) FROM sign_in_attempt").fetchone()[0] == 5


def test_new_passphrase_ends_every_session(conn) -> None:  # type: ignore[no-untyped-def]
    set_passphrase(conn, GOOD)
    t = sign_in(conn, GOOD, NOW)
    set_passphrase(conn, "another long passphrase")
    assert resolve_session(conn, t, NOW) is None
    assert sign_in(conn, "another long passphrase", NOW)


def test_short_passphrase_refused(conn) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(WeakPassphrase):
        set_passphrase(conn, "x" * 11)
    assert not is_set_up(conn)
    set_passphrase(conn, "x" * 12)
    assert is_set_up(conn)


def test_sign_in_before_setup(conn) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(NotSetUp):
        sign_in(conn, GOOD, NOW)


def test_old_rows_are_cleaned_up(conn) -> None:  # type: ignore[no-untyped-def]
    set_passphrase(conn, GOOD)
    old = sign_in(conn, GOOD, NOW)
    with pytest.raises(WrongPassphrase):
        sign_in(conn, "nope", NOW)
    later = NOW + timedelta(days=31)
    sign_in(conn, GOOD, later)
    assert resolve_session(conn, old, NOW) is None
    assert conn.execute("SELECT count(*) FROM session").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM sign_in_attempt").fetchone()[0] == 1


def test_naive_now_refused(conn) -> None:  # type: ignore[no-untyped-def]
    set_passphrase(conn, GOOD)
    with pytest.raises(ValueError):
        sign_in(conn, GOOD, datetime(2026, 12, 10))


def _run_cli(monkeypatch, tmp_path: Path, answers: list[str]) -> int:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(cli, "load_config", lambda: Config(data_root=tmp_path))
    it = iter(answers)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(it))
    return cli.main(["set-passphrase"])


def test_subcommand_sets_passphrase(monkeypatch, tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    assert _run_cli(monkeypatch, tmp_path, [GOOD, GOOD]) == 0
    out = capsys.readouterr()
    assert "Passphrase set. Every signed-in device must sign in again." in out.out
    assert GOOD not in out.out + out.err
    c = open_db(db_path(Config(data_root=tmp_path), Store.OPS))
    assert sign_in(c, GOOD, NOW)


def test_subcommand_mismatch(monkeypatch, tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    assert _run_cli(monkeypatch, tmp_path, [GOOD, "something else entirely"]) == 1
    assert capsys.readouterr().err
    c = open_db(db_path(Config(data_root=tmp_path), Store.OPS))
    assert not is_set_up(c)


def test_subcommand_weak(monkeypatch, tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    assert _run_cli(monkeypatch, tmp_path, ["short", "short"]) == 1
    assert "12" in capsys.readouterr().err


def test_parallel_guesses_are_counted_before_checking(tmp_path: Path) -> None:
    import threading

    path = tmp_path / "ops.db"
    c = open_db(path)
    migrate(c, Store.OPS)
    set_passphrase(c, GOOD)
    barrier = threading.Barrier(10)
    results: list[str] = []

    def guess() -> None:
        own = open_db(path)
        barrier.wait()
        try:
            sign_in(own, "nope nope nope", NOW)
        except WrongPassphrase:
            results.append("wrong")
        except TooManyAttempts:
            results.append("locked")
        finally:
            own.close()

    threads = [threading.Thread(target=guess) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["locked"] * 5 + ["wrong"] * 5
    with pytest.raises(TooManyAttempts):
        sign_in(c, GOOD, NOW)


def _run_cli_stdin(monkeypatch, tmp_path: Path, stdin_text: str) -> int:  # type: ignore[no-untyped-def]
    import io
    import sys

    monkeypatch.setattr(cli, "load_config", lambda: Config(data_root=tmp_path))
    monkeypatch.setenv("CLEAR_PASSPHRASE_STDIN", "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))

    def no_tty(prompt: str = "") -> str:
        raise AssertionError("getpass must not be used when CLEAR_PASSPHRASE_STDIN=1")

    monkeypatch.setattr(getpass, "getpass", no_tty)
    return cli.main(["set-passphrase"])


def test_subcommand_reads_two_lines_from_stdin_when_asked(monkeypatch, tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    assert _run_cli_stdin(monkeypatch, tmp_path, f"{GOOD}\r\n{GOOD}\n") == 0
    out = capsys.readouterr()
    assert GOOD not in out.out + out.err
    c = open_db(db_path(Config(data_root=tmp_path), Store.OPS))
    assert sign_in(c, GOOD, NOW)


def test_subcommand_stdin_mismatch_changes_nothing(monkeypatch, tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    assert _run_cli_stdin(monkeypatch, tmp_path, f"{GOOD}\nsomething else entirely\n") == 1
    assert capsys.readouterr().err
    c = open_db(db_path(Config(data_root=tmp_path), Store.OPS))
    assert not is_set_up(c)


def test_subcommand_stdin_with_one_line_changes_nothing(monkeypatch, tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    assert _run_cli_stdin(monkeypatch, tmp_path, f"{GOOD}\n") == 1
    c = open_db(db_path(Config(data_root=tmp_path), Store.OPS))
    assert not is_set_up(c)


def test_subcommand_takes_no_passphrase_argument() -> None:
    with pytest.raises(SystemExit):
        cli.main(["set-passphrase", GOOD])
