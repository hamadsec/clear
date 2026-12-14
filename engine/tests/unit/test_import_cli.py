"""`python -m clear import ...`: the owner's command for bringing a folder in."""

import signal
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import clear.__main__ as cli
from clear.config import Config
from clear.db import StoreBusy, open_db
from clear.imports.revert import TAKEN_OVER, ImportRunning
from clear.stores import Store, db_path
from tests.unit.backup_helpers import build
from tests.unit.import_helpers import fake_mounts, make_corpus


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    c = replace(Config(), data_root=tmp_path / "data", timezone="Europe/Helsinki")
    build(c)
    monkeypatch.setattr(cli, "load_config", lambda: c)
    return c


@pytest.fixture
def src(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = make_corpus(tmp_path / "source")
    reports = tmp_path / "reports"
    reports.mkdir()
    monkeypatch.setattr(cli, "IMPORT_SOURCE", root)
    monkeypatch.setattr(cli, "IMPORT_REPORTS", reports)
    monkeypatch.setattr(cli, "MOUNTS", fake_mounts(tmp_path / "proc", root))
    return root


def batches(cfg: Config) -> list[tuple[str, str]]:
    conn = open_db(db_path(cfg, Store.HOLDINGS), readonly=True)
    try:
        rows = conn.execute("SELECT id, status FROM import_batch ORDER BY started_at").fetchall()
        return [(r["id"], r["status"]) for r in rows]
    finally:
        conn.close()


def visible_items(cfg: Config) -> int:
    conn = open_db(db_path(cfg, Store.HOLDINGS), readonly=True)
    try:
        return int(
            conn.execute(
                "SELECT count(*) FROM item i LEFT JOIN import_batch b ON b.id = i.import_batch_id "
                "WHERE i.import_batch_id IS NULL OR b.status = 'complete'"
            ).fetchone()[0]
        )
    finally:
        conn.close()


def test_cli_refuses_without_layer(
    src: Path, cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["import", "run", "--name", "made-up", "--yes"]) == 2
    err = capsys.readouterr().err
    assert "Say --layer own (you wrote it) or --layer external (someone else did)" in err
    assert batches(cfg) == []


def test_cli_refuses_a_layer_it_does_not_know(
    src: Path, cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["import", "run", "--name", "made-up", "--layer", "mine", "--yes"]) == 2
    assert "--layer own" in capsys.readouterr().err and batches(cfg) == []


def test_cli_refuses_an_unknown_group(
    src: Path, cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["import", "run", "--name", "x", "--layer", "own", "--only", "pictures", "--yes"]
    assert cli.main(argv) == 2
    err = capsys.readouterr().err
    assert "pictures" in err
    assert "notes, documents, photos, audio, other" in err
    assert cli.main(["import", "estimate", "--only", "notes,,photos"]) == 2
    assert batches(cfg) == []


def test_cli_estimate_shows_the_whole_folder_and_writes_nothing(
    src: Path, cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["import", "estimate", "--only", "notes"]) == 0
    out = capsys.readouterr().out
    assert "11 files in the folder" in out
    assert "photos" in out and "2 notes" in out
    assert "Fits: yes" in out
    assert batches(cfg) == []


def test_cli_run_with_yes_completes(
    src: Path, cfg: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["import", "run", "--name", "made-up", "--layer", "external", "--yes"]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "Completed and verified" in out
    assert "Found 11 files: 9 imported, 2 skipped, 0 failed." in out
    (report,) = (tmp_path / "reports").iterdir()
    assert str(report.name) in out
    assert [s for _, s in batches(cfg)] == ["complete"]


def test_cli_run_asks_first(
    src: Path, cfg: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked: list[str] = []

    def answer(prompt: str = "") -> str:
        asked.append(prompt)
        return "no"

    monkeypatch.setattr("builtins.input", answer)
    argv = ["import", "run", "--name", "made-up", "--layer", "own", "--only", "notes"]
    assert cli.main(argv) == 2
    (prompt,) = asked
    assert prompt.startswith("Import 2 files (")
    assert "GB) from notes as own?" in prompt
    assert "The other 8 files in the folder are left for another batch." in prompt
    assert prompt.endswith("Type yes: ")
    assert batches(cfg) == []


def test_cli_refuses_a_folder_shared_writable(
    src: Path, cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    monkeypatch.setattr(cli, "MOUNTS", fake_mounts(tmp_path / "rw", src, options="rw,relatime"))
    assert cli.main(["import", "run", "--name", "x", "--layer", "own", "--yes"]) == 2
    assert "read-only" in capsys.readouterr().err
    assert batches(cfg) == []


def test_cli_list_report_and_revert(
    src: Path, cfg: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["import", "run", "--name", "made-up one", "--layer", "own", "--yes"]) == 0
    ((bid, _),) = batches(cfg)
    capsys.readouterr()
    assert cli.main(["import", "list"]) == 0
    out = capsys.readouterr().out
    assert bid in out and "made-up one" in out and "complete" in out and "own" in out
    assert cli.main(["import", "report", bid]) == 0
    assert capsys.readouterr().out.startswith("# Import: made-up one")
    assert cli.main(["import", "report", "no-such-import"]) == 2
    monkeypatch.setattr("builtins.input", lambda prompt="": "yes")
    assert cli.main(["import", "revert", bid]) == 0
    assert "Undone" in capsys.readouterr().out
    assert [s for _, s in batches(cfg)] == ["reverted"] and visible_items(cfg) == 0


def test_cli_revert_asks_first(
    src: Path, cfg: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["import", "run", "--name", "made-up", "--layer", "own", "--yes"]) == 0
    ((bid, _),) = batches(cfg)
    held = visible_items(cfg)
    asked: list[str] = []

    def answer(prompt: str = "") -> str:
        asked.append(prompt)
        return "no"

    monkeypatch.setattr("builtins.input", answer)
    assert cli.main(["import", "revert", bid]) == 2
    assert asked == ["Undo it? Type yes: "]
    assert "made-up" in capsys.readouterr().out
    assert [s for _, s in batches(cfg)] == ["complete"] and visible_items(cfg) == held == 9


def test_f15_sigterm_stops_an_import_like_ctrl_c(
    src: Path, cfg: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from clear.imports import run as run_module

    def stop(*args: object, **kwargs: object) -> None:
        signal.raise_signal(signal.SIGTERM)

    before = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(run_module, "verify_batch", stop)
    assert cli.main(["import", "run", "--name", "made-up", "--layer", "own", "--yes"]) == 1
    assert "interrupted" in capsys.readouterr().err
    assert [s for _, s in batches(cfg)] == ["reverted"]
    assert signal.getsignal(signal.SIGTERM) == before


def test_the_summary_says_where_the_report_is_on_the_owners_machine(
    src: Path, cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    monkeypatch.setenv("CLEAR_IMPORT_REPORTS_SHOWN", "./import-reports")
    assert cli.main(["import", "run", "--name", "made-up", "--layer", "own", "--yes"]) == 0
    out = capsys.readouterr().out
    (report,) = (tmp_path / "reports").iterdir()
    assert f"The report is at import-reports/{report.name} in your Clear install folder." in out
    assert str(tmp_path / "reports") not in out


def test_report_location_follows_the_configured_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    name = Path("/reports/20261214T000000Z-made-up.md")
    for given, shown in (
        ("./import-reports", f"import-reports/{name.name} in your Clear install folder"),
        (r"D:\made-up\reports", r"D:\made-up\reports\20261214T000000Z-made-up.md"),
        ("/srv/made-up/reports/", "/srv/made-up/reports/20261214T000000Z-made-up.md"),
        ("", "/reports/20261214T000000Z-made-up.md"),
    ):
        monkeypatch.setenv("CLEAR_IMPORT_REPORTS_SHOWN", given)
        assert cli._show_report(name) == shown, given


def test_f15_sigterm_after_completion_says_the_import_stays(
    src: Path, cfg: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from clear.imports import run as run_module

    real = run_module._finish_complete

    def then_stop(*args: Any, **kwargs: Any) -> Any:
        real(*args, **kwargs)
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(run_module, "_finish_complete", then_stop)
    assert cli.main(["import", "run", "--name", "made-up", "--layer", "own", "--yes"]) == 0
    err = capsys.readouterr().err
    ((bid, status),) = batches(cfg)
    assert status == "complete" and visible_items(cfg) == 9
    assert f"Import {bid} is complete and stays" in err and "undone" not in err


def test_cli_one_file_is_one_file(
    src: Path, cfg: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked: list[str] = []

    def answer(prompt: str = "") -> str:
        asked.append(prompt)
        return "no"

    monkeypatch.setattr("builtins.input", answer)
    assert cli.main(["import", "run", "--name", "x", "--layer", "own", "--only", "audio"]) == 2
    assert asked[0].startswith("Import 1 file (")
    assert "The other 9 files in the folder" in asked[0]


def test_cli_report_of_a_complete_import_without_one_says_so(
    src: Path, cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["import", "run", "--name", "made-up", "--layer", "own", "--yes"]) == 0
    ((bid, _),) = batches(cfg)
    conn = open_db(db_path(cfg, Store.HOLDINGS))
    with conn:
        conn.execute("UPDATE import_batch SET report = NULL WHERE id = ?", (bid,))
    conn.close()
    capsys.readouterr()
    assert cli.main(["import", "report", bid]) == 1
    err = capsys.readouterr().err
    assert f"Import {bid} is complete, but its report could not be made." in err
    assert "has not finished" not in err


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (StoreBusy("database is locked"), "Clear's database is busy; try again in a minute."),
        (ImportRunning(TAKEN_OVER), TAKEN_OVER),
        (ValueError("made-up"), "The import command failed: ValueError."),
    ],
)
def test_cli_any_other_error_is_one_plain_line(
    src: Path, cfg: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    error: Exception, said: str,
) -> None:  # fmt: skip
    def fail() -> int:
        raise error

    monkeypatch.setattr(cli, "_import_list", fail)
    assert cli.main(["import", "list"]) == 1
    assert capsys.readouterr().err == said + "\n"
