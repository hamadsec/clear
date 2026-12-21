"""Model settings per point, the provider policy, the cap, permitted layers and the key slots."""

import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from clear.db import open_db
from clear.interpret.settings import (
    DEFAULTS,
    POINTS,
    InterpretSettings,
    PointSetting,
    ProviderPolicy,
    load_settings,
    read_key,
    save_settings,
)
from clear.migrate import migrate
from clear.stores import Store

MADE_UP_KEY = "not-a-real-key"  # noqa: S105 - made up, never a real key


@pytest.fixture
def ops(tmp_path: Path) -> sqlite3.Connection:
    c = open_db(tmp_path / "ops.db")
    migrate(c, Store.OPS)
    return c


def stored(ops: sqlite3.Connection) -> dict[str, str]:
    rows = ops.execute("SELECT key, value FROM setting WHERE key LIKE 'interpret.%'").fetchall()
    return {r["key"]: r["value"] for r in rows}


def test_fr_19_2_model_per_point_changes_without_restart(ops: sqlite3.Connection) -> None:
    s = load_settings(ops)
    points = dict(s.points)
    points["derive"] = replace(points["derive"], model="made-up/model-2:free", key_slot="second")
    points["embed"] = replace(points["embed"], enabled=False)
    save_settings(ops, replace(s, points=points))
    again = load_settings(ops)
    assert again.points["derive"] == PointSetting(
        model="made-up/model-2:free", key_slot="second", enabled=True
    )
    assert again.points["embed"].enabled is False
    assert again.points["choose"] == s.points["choose"]


def test_fr_19_5_locked_can_never_be_a_permitted_layer(ops: sqlite3.Connection) -> None:
    s = load_settings(ops)
    bad: Any = frozenset({"locked"})
    with pytest.raises(ValueError, match="own and external"):
        save_settings(ops, replace(s, layers=bad))
    with pytest.raises(ValueError, match="own and external"):
        save_settings(ops, replace(s, layers=frozenset({"own", *bad})))
    assert load_settings(ops).layers == frozenset({"own", "external"})


def test_fr_19_5_a_stored_layer_outside_own_and_external_is_never_loaded(
    ops: sqlite3.Connection,
) -> None:
    ops.execute(
        "INSERT INTO setting (key, value) VALUES ('interpret.layers', '[\"own\", \"locked\"]')"
    )
    with pytest.raises(ValueError, match="own and external"):
        load_settings(ops)


def test_fr_19_6_empty_key_file_is_no_key(tmp_path: Path) -> None:
    for text in ("", "\n", "  \r\n"):
        (tmp_path / "openrouter_key").write_text(text, encoding="ascii")
        assert read_key("main", tmp_path) is None
    assert read_key("second", tmp_path) is None  # no file at all: no key


def test_read_key_strips_and_reads_each_slot_from_its_own_secret(tmp_path: Path) -> None:
    (tmp_path / "openrouter_key").write_text(MADE_UP_KEY + "\n", encoding="ascii")
    (tmp_path / "openrouter_key_2").write_text(f"  {MADE_UP_KEY}-two\r\n", encoding="ascii")
    assert read_key("main", tmp_path) == MADE_UP_KEY
    assert read_key("second", tmp_path) == MADE_UP_KEY + "-two"


@pytest.mark.parametrize("raw", [b"made-up\xffkey", b"made-up key", b"made-up\nkey"])
def test_a_key_file_that_is_not_one_plain_line_is_refused_without_showing_it(
    tmp_path: Path, raw: bytes
) -> None:
    (tmp_path / "openrouter_key").write_bytes(raw)
    with pytest.raises(ValueError) as e:
        read_key("main", tmp_path)
    assert "made-up" not in str(e.value)
    # No chained decode error either: its message would quote bytes of the file.
    assert e.value.__cause__ is None
    assert e.value.__context__ is None or e.value.__suppress_context__


def test_nfr_9_1_no_cap_set_means_nothing_is_sent(ops: sqlite3.Connection) -> None:
    assert load_settings(ops).cap_usd is None
    s = replace(load_settings(ops), cap_usd=10.0)
    save_settings(ops, s)
    assert load_settings(ops).cap_usd == 10.0
    save_settings(ops, replace(s, cap_usd=None))
    assert load_settings(ops).cap_usd is None


def test_defaults_follow_d1_b(ops: sqlite3.Connection) -> None:
    s = load_settings(ops)
    assert set(s.points) == set(POINTS) == {"derive", "choose", "read", "transcribe", "embed"}
    glm, gemini = "z-ai/glm-5.3-flash", "google/gemini-4-hydrogen"
    assert s.points["derive"] == PointSetting(glm, "main", True)
    assert s.points["choose"] == PointSetting(glm, "main", True)
    # Pre-flight F2: scanned PDFs go to a model that reads files, metered as `read`.
    assert s.points["read"] == PointSetting(glm, "main", True, scan_model=gemini)
    assert s.points["transcribe"] == PointSetting(gemini, "main", True)
    assert s.points["embed"] == PointSetting("baai/bge-m3", "second", True)
    assert s.policy == ProviderPolicy(
        zdr=True,
        data_collection="deny",
        ignore=(
            "z-ai",
            "siliconflow",
            "baidu",
            "stepfun",
            "alibaba",
            "streamlake",
            "moonshotai",
            "minimax",
        ),
    )
    assert s.layers == frozenset({"own", "external"})  # pre-flight F30
    assert s.points == DEFAULTS
    assert stored(ops).keys() == {"interpret.from"}  # loading writes nothing


def test_interpret_from_is_the_migration_time_and_is_set_once(ops: sqlite3.Connection) -> None:
    s = load_settings(ops)
    (raw,) = ops.execute("SELECT value FROM setting WHERE key = 'interpret.from'").fetchone()
    assert f'"{s.interpret_from}"' == raw
    assert len(s.interpret_from) == len("2026-12-21T10:00:00.000000Z")
    assert s.interpret_from.endswith("Z")
    save_settings(ops, s)  # unchanged: fine
    with pytest.raises(ValueError, match="set once"):
        save_settings(ops, replace(s, interpret_from="2020-01-01T00:00:00.000000Z"))
    assert load_settings(ops).interpret_from == s.interpret_from


def test_pre_flight_f10_an_unmigrated_store_is_an_error_not_a_default(
    ops: sqlite3.Connection,
) -> None:
    ops.execute("DELETE FROM setting WHERE key = 'interpret.from'")
    with pytest.raises(RuntimeError, match="not been migrated"):
        load_settings(ops)


def _with(s: InterpretSettings, **point: object) -> InterpretSettings:
    points = dict(s.points)
    points["read"] = replace(points["read"], **point)  # type: ignore[arg-type]
    return replace(s, points=points)


@pytest.mark.parametrize(
    ("change", "words"),
    [
        (lambda s: _with(s, model="Upper/Case"), "model"),
        (lambda s: _with(s, model="no-slash"), "model"),
        (lambda s: _with(s, model="a/b c"), "model"),
        (lambda s: _with(s, model=""), "model"),
        (lambda s: _with(s, scan_model="https://x/y"), "model"),
        (lambda s: _with(s, key_slot="third"), "key slot"),
        (lambda s: _with(s, enabled="yes"), "on or off"),
        (lambda s: replace(s, cap_usd=-0.01), "between 0 and 1000"),
        (lambda s: replace(s, cap_usd=1000.01), "between 0 and 1000"),
        (lambda s: replace(s, cap_usd=float("nan")), "between 0 and 1000"),
        (lambda s: replace(s, cap_usd=True), "between 0 and 1000"),
        (lambda s: replace(s, policy=replace(s.policy, ignore=("Z-AI",))), "provider"),
        (lambda s: replace(s, policy=replace(s.policy, ignore=("a b",))), "provider"),
        (lambda s: replace(s, policy=replace(s.policy, ignore=("",))), "provider"),
        (lambda s: replace(s, policy=replace(s.policy, data_collection="maybe")), "allow or deny"),
        (lambda s: replace(s, policy=replace(s.policy, zdr="yes")), "zero data retention"),
        (lambda s: replace(s, points={k: v for k, v in s.points.items() if k != "read"}), "point"),
    ],
)
def test_save_refuses_a_bad_value_and_writes_nothing(
    ops: sqlite3.Connection, change: Any, words: str
) -> None:
    before = load_settings(ops)
    with pytest.raises(ValueError, match=words):
        save_settings(ops, change(before))
    assert stored(ops).keys() == {"interpret.from"}
    assert load_settings(ops) == before


def test_save_accepts_the_edges(ops: sqlite3.Connection) -> None:
    s = load_settings(ops)
    for cap in (0.0, 1000.0, 10):
        save_settings(ops, replace(s, cap_usd=cap))
        assert load_settings(ops).cap_usd == cap
    open_policy = ProviderPolicy(zdr=False, data_collection="allow", ignore=())
    save_settings(ops, replace(s, policy=open_policy, layers=frozenset({"own"})))
    assert load_settings(ops).policy == open_policy
    assert load_settings(ops).layers == frozenset({"own"})
    save_settings(ops, _with(s, scan_model=None))
    assert load_settings(ops).points["read"].scan_model is None


def test_other_settings_are_left_alone(ops: sqlite3.Connection) -> None:
    ops.execute("INSERT INTO setting (key, value) VALUES ('help.route', '{\"made\": \"up\"}')")
    save_settings(ops, replace(load_settings(ops), cap_usd=10.0))
    (raw,) = ops.execute("SELECT value FROM setting WHERE key = 'help.route'").fetchone()
    assert raw == '{"made": "up"}'
