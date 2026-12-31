"""Model settings per point, the provider policy, the cap, permitted layers and the key slots."""

import json
import os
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
    key_problem,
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
    s = load_settings(ops)
    assert s.layers == frozenset()  # fails closed: no layer is read
    assert any("layers" in d for d in s.damaged)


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
def test_a_key_file_that_is_not_one_plain_line_is_no_key_with_a_plain_reason(
    tmp_path: Path, raw: bytes
) -> None:
    (tmp_path / "openrouter_key").write_bytes(raw)
    assert read_key("main", tmp_path) is None
    reason = key_problem("main", tmp_path)
    assert reason is not None
    assert "main key file" in reason
    assert "made-up" not in reason


def test_key_problem_names_no_key_and_nothing_for_a_good_key(tmp_path: Path) -> None:
    assert key_problem("second", tmp_path) == "there is no key in the second slot"
    (tmp_path / "openrouter_key").write_text("\n", encoding="ascii")
    assert key_problem("main", tmp_path) == "there is no key in the main slot"
    (tmp_path / "openrouter_key").write_text(MADE_UP_KEY, encoding="ascii")
    assert key_problem("main", tmp_path) is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file; the dev image runs as 10001")
def test_a_key_file_the_worker_cannot_read_is_no_key_not_a_crash(tmp_path: Path) -> None:
    path = tmp_path / "openrouter_key"
    path.write_text(MADE_UP_KEY, encoding="ascii")
    path.chmod(0o000)
    try:
        assert read_key("main", tmp_path) is None
        reason = key_problem("main", tmp_path)
        assert reason == "the main key file cannot be read by Clear: check its permissions"
    finally:
        path.chmod(0o600)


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
            # Headquartered in China on OpenRouter's live provider list, 2026-12-21.
            "deepseek",
            "nex-agi",
            "novita",
            "xiaomi",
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


@pytest.mark.parametrize(
    "raw",
    [
        '""',
        '"zzz"',
        '"2026-12-21"',
        '"2026-12-21T10:00:00Z"',
        '"2026-13-45T99:99:99.000000Z"',
        '" 2026-12-21T10:00:00.000000Z"',
        '"2026-12-21T10:00:00.000000Z\\n"',
        '"2026-12-21T10:00:00.000000+00:00"',
        "42",
        "null",
    ],
)
def test_m3_a_start_moment_that_is_not_a_utc_timestamp_fails_closed(
    ops: sqlite3.Connection, raw: str
) -> None:
    ops.execute("UPDATE setting SET value = ? WHERE key = 'interpret.from'", (raw,))
    with pytest.raises(RuntimeError, match="interpret.from"):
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


def _store(ops: sqlite3.Connection, key: str, raw: str) -> None:
    ops.execute(
        "INSERT INTO setting (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, raw),
    )


def _turned_off(ops: sqlite3.Connection) -> InterpretSettings:
    s = load_settings(ops)
    points = dict(s.points)
    points["transcribe"] = replace(points["transcribe"], enabled=False)
    save_settings(ops, replace(s, points=points))
    return load_settings(ops)


def _all_off(s: InterpretSettings) -> bool:
    return not any(p.enabled for p in s.points.values())


@pytest.mark.parametrize(
    "raw",
    [
        "[]",  # not an object
        "{not json",
        '"text"',
        json.dumps({"transcribe": {"model": "google/gemini-4-hydrogen", "key_slot": "main"}}),
        json.dumps({"transcribe": {"model": "BAD", "key_slot": "main", "enabled": False}}),
        json.dumps({"transcribe": "off"}),
    ],
)
def test_review_m2_damaged_point_settings_fail_closed(ops: sqlite3.Connection, raw: str) -> None:
    s = _turned_off(ops)
    assert s.points["transcribe"].enabled is False and not s.damaged
    _store(ops, "interpret.points", raw)
    damaged = load_settings(ops)
    assert _all_off(damaged)  # never back on: nothing is sent
    assert damaged.damaged == (
        "the stored point settings are damaged, so every point is off until the settings "
        "are saved again",
    )
    # Saving valid settings repairs it.
    save_settings(ops, s)
    repaired = load_settings(ops)
    assert repaired == s and not repaired.damaged


@pytest.mark.parametrize(
    ("key", "raw", "closed"),
    [
        ("interpret.policy", '{"zdr": "yes", "data_collection": "deny", "ignore": []}', "policy"),
        ("interpret.policy", "{broken", "policy"),
        ("interpret.cap_usd", '"ten"', "cap"),
        ("interpret.cap_usd", "-5", "cap"),
        ("interpret.layers", '"own"', "layers"),
        ("interpret.layers", '["own", "locked"]', "layers"),
    ],
)
def test_review_m2_any_damaged_setting_fails_closed_and_is_reported(
    ops: sqlite3.Connection, key: str, raw: str, closed: str
) -> None:
    good = load_settings(ops)
    _store(ops, key, raw)
    s = load_settings(ops)
    assert len(s.damaged) == 1
    if closed == "policy":
        assert _all_off(s) and s.policy == good.policy  # strictest policy, nothing sent
        assert "provider policy" in s.damaged[0]
    elif closed == "cap":
        assert s.cap_usd is None and "monthly limit" in s.damaged[0]  # no cap: nothing sent
    else:
        assert s.layers == frozenset() and "layers" in s.damaged[0]
    save_settings(ops, replace(s, points=good.points))
    assert not load_settings(ops).damaged


@pytest.mark.parametrize(
    ("key", "raw", "closed"),
    [
        ("interpret.layers", "[[1]]", "layers"),  # unhashable: TypeError in frozenset
        ("interpret.layers", '[{"a": 1}]', "layers"),
        ("interpret.cap_usd", "1" * 400, "cap"),  # OverflowError in float
        ("interpret.cap_usd", "[" * 100_000 + "]" * 100_000, "cap"),  # RecursionError
        ("interpret.points", "[" * 100_000 + "]" * 100_000, "points"),
        ("interpret.policy", '{"zdr": true, "data_collection": "deny", "ignore": [[1]]}', "policy"),
        ("interpret.points", '{"read": {"model": [], "key_slot": {}, "enabled": true}}', "points"),
    ],
)
def test_review_no_stored_value_can_crash_the_worker(
    ops: sqlite3.Connection, key: str, raw: str, closed: str
) -> None:
    _store(ops, key, raw)
    s = load_settings(ops)
    assert len(s.damaged) == 1
    if closed in ("points", "policy"):
        assert _all_off(s)
    elif closed == "cap":
        assert s.cap_usd is None
    else:
        assert s.layers == frozenset()


def test_search_embed_from_is_set_once_and_read(ops: sqlite3.Connection) -> None:
    """Phase 4 Task 2: set at the first api start of a Clear with the search index; a valid
    value stays; damage is repaired to the time of the start (earlier items then wait)."""
    from datetime import UTC, datetime

    from clear.interpret.settings import K_EMBED_FROM, ensure_embed_from, save_settings

    assert load_settings(ops).embed_from is None  # not set: every passage waits
    first = datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert ensure_embed_from(ops, first)
    assert load_settings(ops).embed_from == "2027-01-02T03:04:05.000000Z"
    assert not ensure_embed_from(ops, datetime(2027, 6, 1, tzinfo=UTC))
    save_settings(ops, replace(load_settings(ops), cap_usd=3.0))
    assert load_settings(ops).embed_from == "2027-01-02T03:04:05.000000Z"
    ops.execute("UPDATE setting SET value = '\"yesterday\"' WHERE key = ?", (K_EMBED_FROM,))
    assert load_settings(ops).embed_from is None
    assert ensure_embed_from(ops, datetime(2027, 6, 1, tzinfo=UTC))
    assert load_settings(ops).embed_from == "2027-06-01T00:00:00.000000Z"
