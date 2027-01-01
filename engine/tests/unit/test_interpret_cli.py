"""`python -m clear interpret ...` and `settings ...`: the owner's commands until Phase 6.

Thin wrappers over the same functions as the routes. Mock transport only: no test reaches the
real OpenRouter. Every text, number and file here is made up (FR-21.10)."""

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import clear.__main__ as cli
from clear.api.app import start_stores
from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.config import Config
from clear.db import open_db
from clear.help.route import help_route
from clear.interpret.apply import current_facts
from clear.interpret.loop import Worker
from clear.interpret.settings import load_settings, save_settings
from clear.stores import Store, artifact_root, db_path
from tests.unit.interpret_helpers import (
    CHAT_MODEL,
    MADE_UP_KEY,
    MADE_UP_KEY_2,
    NOTE,
    READ_TEXT,
    SPOKEN,
    Fake,
    Recorder,
    chat_reply,
    proposal,
    seed_catalog,
    wire_fact,
)

HOLDINGS_TABLES = ("item", "proposal", "fact", "reading", "interpret_state", "item_flag", "change")


def _open(cfg: Config, store: Store) -> sqlite3.Connection:
    return open_db(db_path(cfg, store))


@pytest.fixture
def transport() -> Recorder:
    return Recorder(Fake())


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transport: Recorder) -> Iterator[Config]:
    c = replace(Config(), data_root=tmp_path / "data", timezone="UTC")
    start_stores(c)
    ops = _open(c, Store.OPS)
    try:
        seed_catalog(ops)
        save_settings(ops, replace(load_settings(ops), cap_usd=10.0))
    finally:
        ops.close()
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "openrouter_key").write_text(MADE_UP_KEY, encoding="ascii")
    (secrets / "openrouter_key_2").write_text(MADE_UP_KEY_2, encoding="ascii")
    monkeypatch.setattr(cli, "load_config", lambda: c)
    monkeypatch.setattr(cli, "SECRETS", secrets)
    monkeypatch.setattr(cli, "_transport", lambda: transport.transport())
    yield c


def _rows(cfg: Config, store: Store, tables: tuple[str, ...]) -> dict[str, int]:
    conn = _open(cfg, store)
    try:
        return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}  # noqa: S608
    finally:
        conn.close()


def _calls(cfg: Config) -> list[sqlite3.Row]:
    conn = _open(cfg, Store.OPS)
    try:
        return conn.execute("SELECT * FROM model_call").fetchall()
    finally:
        conn.close()


# --- interpret try ---------------------------------------------------------------------------


def test_try_stores_nothing(
    cfg: Config, transport: Recorder, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sample = tmp_path / "made-up-note.txt"
    sample.write_text(NOTE, encoding="utf-8")
    before = _rows(cfg, Store.HOLDINGS, HOLDINGS_TABLES)
    assert cli.main(["interpret", "try", "--point", "derive", "--file", str(sample)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["point"] == "derive" and out["model"] == CHAT_MODEL
    assert {o["value"] for o in out["reply"]["operations"]} >= {"Tampere", "Aino Virtanen"}
    assert out["check"] == "every operation passes the code's rules"
    assert _rows(cfg, Store.HOLDINGS, HOLDINGS_TABLES) == before
    calls = _calls(cfg)  # metered: one call, tied to no item
    assert [(c["point"], c["item_id"], c["outcome"]) for c in calls] == [("derive", None, "ok")]
    assert len([b for b in transport.bodies if "messages" in b]) == 1


def test_try_says_a_reply_with_every_fact_left_out_is_rejected(
    cfg: Config, transport: Recorder, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vague = wire_fact(type="amount", quote="Lasku", value="Lasku")  # the amount left null
    transport.handler = Fake(on={"derive": lambda b: chat_reply(proposal(vague))})
    sample = tmp_path / "made-up-note.txt"
    sample.write_text(NOTE, encoding="utf-8")
    assert cli.main(["interpret", "try", "--point", "derive", "--file", str(sample)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["check"] == (
        "rejected: 1 fact was left out because it broke a rule "
        "(operation 1: an amount must be a decimal number)"
    )


def test_try_reads_a_photo_and_transcribes_a_recording(
    cfg: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    photo = tmp_path / "made-up-receipt.png"
    photo.write_bytes(b"\x89PNG made-up receipt photo")
    assert cli.main(["interpret", "try", "--point", "read", "--file", str(photo)]) == 0
    assert json.loads(capsys.readouterr().out)["reply"]["text"] == READ_TEXT
    voice = tmp_path / "made-up-voice.m4a"
    voice.write_bytes(b"made-up m4a bytes")
    assert cli.main(["interpret", "try", "--point", "transcribe", "--file", str(voice)]) == 0
    assert json.loads(capsys.readouterr().out)["reply"]["text"] == SPOKEN


def test_try_refuses_a_file_the_point_cannot_take(
    cfg: Config, transport: Recorder, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    blob = tmp_path / "made-up.bin"
    blob.write_bytes(b"made-up")
    assert cli.main(["interpret", "try", "--point", "read", "--file", str(blob)]) == 2
    assert cli.main(["interpret", "try", "--point", "derive", "--file", str(tmp_path / "x")]) == 2
    assert transport.requests == [] and _calls(cfg) == []
    assert "Nothing was sent" in capsys.readouterr().err


def test_try_says_a_provider_error_plainly(
    cfg: Config, transport: Recorder, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import httpx

    transport.handler = Fake(on={"derive": lambda b: httpx.Response(402, json={})})
    sample = tmp_path / "made-up-note.txt"
    sample.write_text(NOTE, encoding="utf-8")
    assert cli.main(["interpret", "try", "--point", "derive", "--file", str(sample)]) == 1
    err = capsys.readouterr().err
    assert "credit" in err and MADE_UP_KEY not in err


# --- interpret estimate, queue, show ---------------------------------------------------------


def _hold_everything(cfg: Config) -> None:
    ops = _open(cfg, Store.OPS)
    try:
        ops.execute(
            "UPDATE setting SET value = ? WHERE key = 'interpret.from'",
            (json.dumps("2999-01-01T00:00:00.000000Z"),),
        )
    finally:
        ops.close()


def _capture(cfg: Config, text: str = NOTE) -> str:
    from clear.capture import record_capture
    from clear.items import ItemStore
    from clear.layers import Actor

    stores = {
        s: ItemStore(_open(cfg, s), ArtifactStore(artifact_root(cfg, s)), recover=False)
        for s in (Store.HOLDINGS, Store.LOCKED)
    }
    audit = AuditLog(_open(cfg, Store.AUDIT), "api")
    try:
        item, _ = record_capture(
            stores,
            audit,
            cfg,
            actor=Actor("owner", "owner"),
            text=text,
            file=None,
            media_type=None,
            locked=False,
            captured_at=None,
            client_capture_id=None,
        )
    finally:
        for st in stores.values():
            st.conn.close()
        audit.conn.close()
    return item.id


def _worker_cycle(cfg: Config, transport: Recorder) -> None:
    import threading

    conns = [_open(cfg, s) for s in (Store.HOLDINGS, Store.OPS, Store.AUDIT)]
    try:
        Worker(
            cfg,
            conns[0],
            ArtifactStore(artifact_root(cfg, Store.HOLDINGS), readonly=True),
            conns[1],
            AuditLog(conns[2], "worker"),
            transport=transport.transport(),
            secrets=cli.SECRETS,
        ).cycle(threading.Event())
    finally:
        for c in conns:
            c.close()


def test_estimate_held_prints_counts_and_a_cost_range(
    cfg: Config, transport: Recorder, capsys: pytest.CaptureFixture[str]
) -> None:
    _hold_everything(cfg)
    _capture(cfg)
    assert cli.main(["interpret", "estimate", "--held"]) == 0
    out = capsys.readouterr().out
    assert "1 item" in out and "notes and other text: 1" in out
    assert "Cost: between $" in out and "Nothing was sent." in out
    assert transport.requests == [] and _calls(cfg) == []
    assert cli.main(["interpret", "estimate", "--batch", "x"]) == 2


def test_estimate_and_queue_failed_say_what_they_left_out(
    cfg: Config, transport: Recorder, capsys: pytest.CaptureFixture[str]
) -> None:
    """Phase 4 review I2: both commands name how many long scans were left out, and why."""
    from clear.interpret.points import TOO_LONG

    long_scan, plain = _capture(cfg), _capture(cfg, "Another made-up note about a red bicycle.")
    holdings = _open(cfg, Store.HOLDINGS)
    try:
        for item, reason in ((long_scan, TOO_LONG), (plain, "tried and could not be read")):
            holdings.execute(
                "INSERT OR REPLACE INTO interpret_state (item_id, status, reason, updated_at) "
                "VALUES (?, 'failed', ?, '2026-03-01T00:00:00.000000Z')",
                (item, reason),
            )
    finally:
        holdings.close()
    assert cli.main(["interpret", "estimate", "--failed"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("1 item failed or rejected")
    assert "Left out: 1 long scan, too long to read in one call" in out
    assert "fail again at once; nothing is sent for them" in out  # review M10
    assert cli.main(["interpret", "queue", "--failed"]) == 0
    out = capsys.readouterr().out
    assert "Queued 1 failed or rejected item" in out
    assert "1 long scan left out: too long to read in one call" in out and long_scan in out
    assert transport.requests == []


def test_estimate_and_queue_actions_send_nothing_and_stand_alone(
    cfg: Config, transport: Recorder, capsys: pytest.CaptureFixture[str]
) -> None:
    """Phase 5, D1: the items with a promise or a date, derived again from what they hold."""
    item = _capture(cfg)
    _worker_cycle(cfg, transport)
    holdings = _open(cfg, Store.HOLDINGS)
    try:  # as an install before Phase 5 holds it: asked in derive/1
        holdings.execute("UPDATE proposal SET vocabulary = 'derive/1' WHERE item_id = ?", (item,))
    finally:
        holdings.close()
    sent = len(transport.requests)
    assert cli.main(["interpret", "estimate", "--actions"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("1 item with a promise or a date, to have their next actions proposed")
    assert "no photo, recording or scan is sent again" in out and "Nothing was sent." in out
    # Review M18: the new facts' meaning entries are made again too, and that is said.
    assert "Not counted: new meaning entries in the search index" in out
    assert len(transport.requests) == sent
    assert cli.main(["interpret", "estimate", "--actions", "--failed"]) == 2
    assert cli.main(["interpret", "queue", "--actions", "--all"]) == 2
    capsys.readouterr()
    assert cli.main(["interpret", "queue", "--actions"]) == 0
    assert "Queued 1 item with a promise or a date" in capsys.readouterr().out
    assert len(transport.requests) == sent


def test_queue_and_show(
    cfg: Config, transport: Recorder, capsys: pytest.CaptureFixture[str]
) -> None:
    _hold_everything(cfg)
    item = _capture(cfg)
    _worker_cycle(cfg, transport)
    assert cli.main(["interpret", "show", item]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "held"
    assert cli.main(["interpret", "queue", "--all"]) == 0
    assert "Queued 1 held item" in capsys.readouterr().out
    _worker_cycle(cfg, transport)
    assert cli.main(["interpret", "show", item]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["state"] == "done" and len(shown["facts"]) == 5
    holdings = _open(cfg, Store.HOLDINGS)
    try:
        assert len(current_facts(holdings, item)) == 5
    finally:
        holdings.close()
    assert cli.main(["interpret", "show", "no-such-item"]) == 2
    assert cli.main(["interpret", "queue"]) == 2
    audit = _open(cfg, Store.AUDIT)
    try:
        ops = [r["op"] for r in audit.execute("SELECT op FROM audit WHERE service = 'api'")]
    finally:
        audit.close()
    # Every attempt is recorded before the read, the one for a missing item too (Task 9 M3).
    assert ops.count("interpret.read") == 3 and ops.count("interpret.queue") == 1


# --- settings --------------------------------------------------------------------------------


def _settings(cfg: Config) -> Any:
    ops = _open(cfg, Store.OPS)
    try:
        return load_settings(ops)
    finally:
        ops.close()


def test_settings_set_and_show(cfg: Config, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["settings", "set", "interpret.cap_usd", "25"]) == 0
    assert _settings(cfg).cap_usd == 25.0
    assert (
        cli.main(["settings", "set", "interpret.points.derive.model", "google/gemini-4-hydrogen"])
        == 0
    )
    assert _settings(cfg).points["derive"].model == "google/gemini-4-hydrogen"
    assert cli.main(["settings", "set", "interpret.points.embed.enabled", "false"]) == 0
    assert _settings(cfg).points["embed"].enabled is False
    assert cli.main(["settings", "set", "interpret.layers", '["own"]']) == 0
    assert _settings(cfg).layers == frozenset({"own"})
    assert cli.main(["settings", "set", "interpret.policy.ignore", '["made-up-host"]']) == 0
    assert _settings(cfg).policy.ignore == ("made-up-host",)
    capsys.readouterr()
    assert cli.main(["settings", "show"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["interpret"]["cap_usd"] == 25.0
    assert shown["interpret"]["points"]["derive"]["model"] == "google/gemini-4-hydrogen"
    assert shown["help"]["route"] is None
    assert MADE_UP_KEY not in json.dumps(shown)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("interpret.cap_usd", "-5"),
        ("interpret.cap_usd", "lots"),
        ("interpret.layers", '["own", "locked"]'),
        ("interpret.points.derive.model", "Not A Model"),
        ("interpret.points.derive.enabled", "1"),
        ("interpret.points.derive.colour", "blue"),
        ("interpret.points.sixth.model", "a/b"),
        ("interpret.policy.zdr", "maybe"),
        ("interpret.from", '"2020-01-01T00:00:00.000000Z"'),
        ("interpret.nothing", "1"),
        (
            "help.route",
            '{"contacts": [{"label": "Made-up", "number": "not a number"}], '
            '"reviewed_on": "2026-12-01"}',
        ),
        ("no.such.key", "1"),
    ],
)
def test_settings_set_refuses_and_changes_nothing(
    cfg: Config, key: str, value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _settings(cfg)
    assert cli.main(["settings", "set", key, value]) == 2
    assert _settings(cfg) == before
    assert "Nothing was changed" in capsys.readouterr().err


def test_settings_set_help_route(cfg: Config) -> None:
    value = json.dumps(
        {
            "contacts": [{"label": "Made-up line", "number": "+00 1234 5678"}],
            "reviewed_on": "2026-12-01",
        }
    )
    assert cli.main(["settings", "set", "help.route", value]) == 0
    ops = _open(cfg, Store.OPS)
    try:
        route = help_route(ops)
    finally:
        ops.close()
    assert route is not None and route.contacts[0].number == "+00 1234 5678"


def test_settings_set_repairs_a_damaged_setting(cfg: Config) -> None:
    ops = _open(cfg, Store.OPS)
    try:
        ops.execute("UPDATE setting SET value = '[[[' WHERE key = 'interpret.points'")
    finally:
        ops.close()
    assert _settings(cfg).damaged
    assert cli.main(["settings", "set", "interpret.cap_usd", "10"]) == 0
    assert _settings(cfg).damaged == ()
    audit = _open(cfg, Store.AUDIT)
    try:
        ops_ = [r["op"] for r in audit.execute("SELECT op FROM audit")]
    finally:
        audit.close()
    assert "settings.change" in ops_
