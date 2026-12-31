"""Model settings per point, the provider policy, the monthly cap, permitted layers, key slots.

Settings live in ops.db `setting` as JSON. The api writes them with `save_settings`; the worker
only reads them, once per cycle. The keys are Docker secrets mounted into the worker alone.
"""

import json
import math
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast, get_args

from clear.db import write_tx

Point = Literal["derive", "choose", "read", "transcribe", "embed"]
KeySlot = Literal["main", "second"]
Layer = Literal["own", "external"]

POINTS: tuple[Point, ...] = get_args(Point)
# The points the worker's loop calls. `choose` and `embed` are used from Phase 4; a missing key in
# the embed point's slot (the second, by default) therefore pauses nothing (Task 2 M3, F15).
LOOP_POINTS: tuple[Point, ...] = ("derive", "read", "transcribe")
KEY_SLOTS: tuple[KeySlot, ...] = get_args(KeySlot)
# The only layers a model may ever read (FR-19.5, FR-11.4). Nothing else is accepted.
READABLE_LAYERS: frozenset[Layer] = frozenset(get_args(Layer))

# Docker secret file per key slot (compose.yaml).
KEY_FILES: dict[KeySlot, str] = {"main": "openrouter_key", "second": "openrouter_key_2"}

MODEL_ID = re.compile(r"^[a-z0-9._-]+/[a-z0-9._:-]+$")
PROVIDER_SLUG = re.compile(r"^[a-z0-9-]+$")
CAP_MAX_USD = 1000.0

K_POINTS, K_POLICY, K_CAP, K_LAYERS, K_FROM = (
    "interpret.points",
    "interpret.policy",
    "interpret.cap_usd",
    "interpret.layers",
    "interpret.from",
)
# Phase 4: passages of items recorded before this moment get no meaning entry until the owner
# queues them (D3). Written once, at the first api start of a Clear that has the search index.
K_EMBED_FROM = "search.embed_from"


@dataclass(frozen=True)
class PointSetting:
    model: str
    key_slot: KeySlot
    enabled: bool
    # `read` only: the model for scanned PDFs, which must take files (pre-flight F2). Metered
    # as point `read`; there is no sixth point.
    scan_model: str | None = None


@dataclass(frozen=True)
class ProviderPolicy:
    zdr: bool
    data_collection: Literal["allow", "deny"]
    ignore: tuple[str, ...]


@dataclass(frozen=True)
class InterpretSettings:
    points: dict[Point, PointSetting]
    policy: ProviderPolicy
    cap_usd: float | None  # None: no cap set -> nothing is sent (NFR-9.1)
    layers: frozenset[Layer]  # FR-11.3, FR-19.4
    interpret_from: str  # items recorded before it are 'held' until queued
    # Passages of items recorded before it wait for the owner (D3). None: not set or damaged,
    # and then every passage waits (the safe side: nothing is sent unasked).
    embed_from: str | None = None
    # Plain sentences, one per stored setting found damaged. Each damaged setting fails closed
    # (nothing sent, nothing read); saving valid settings repairs it. Never written by a save.
    damaged: tuple[str, ...] = ()


# Defaults under owner decision D1 (b), 2026-12-21: zero data retention, no data collection,
# never a China-based host. Architecture 10 leaves model defaults to the builder.
_GLM, _GEMINI = "z-ai/glm-5.3-flash", "google/gemini-4-hydrogen"
DEFAULTS: dict[Point, PointSetting] = {
    "derive": PointSetting(_GLM, "main", True),
    "choose": PointSetting(_GLM, "main", True),
    "read": PointSetting(_GLM, "main", True, scan_model=_GEMINI),
    "transcribe": PointSetting(_GEMINI, "main", True),
    "embed": PointSetting("baai/bge-m3", "second", True),
}
# The ignore slugs are OpenRouter provider slugs; re-checked against the live list before
# each release (pre-flight F33). Zero data retention is the first fence, this list the second.
# Checked 2026-12-21 against https://openrouter.ai/api/v1/providers: every slug exists; the
# last four were added because that list gives their headquarters as China.
DEFAULT_POLICY = ProviderPolicy(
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
        "deepseek",
        "nex-agi",
        "novita",
        "xiaomi",
    ),
)
DEFAULT_LAYERS: frozenset[Layer] = READABLE_LAYERS  # pre-flight F30, Architecture 6.4


# --- validation ------------------------------------------------------------------------------


def _check_model(point: str, model: object) -> None:
    if not isinstance(model, str) or not MODEL_ID.match(model):
        raise ValueError(
            f"the model for {point} must be an OpenRouter model name like '{_GLM}', in lower case"
        )


def _check_point(point: str, p: PointSetting) -> None:
    _check_model(point, p.model)
    if p.scan_model is not None:
        if point != "read":
            raise ValueError(f"only the read point has a model for scanned PDFs, not {point}")
        _check_model(f"{point} (scanned PDFs)", p.scan_model)
    if p.key_slot not in KEY_SLOTS:
        raise ValueError(f"the key slot for {point} must be one of: {', '.join(KEY_SLOTS)}")
    if not isinstance(p.enabled, bool):
        raise ValueError(f"{point} must be switched on or off")


def _check_points(points: object) -> None:
    if not isinstance(points, dict) or set(points) != set(POINTS):
        raise ValueError(f"settings are needed for every point: {', '.join(POINTS)}")
    for point in POINTS:
        p = points[point]
        if not isinstance(p, PointSetting):
            raise ValueError(f"the setting for point {point} is not a point setting")
        _check_point(point, p)


def _check_policy(pol: ProviderPolicy) -> None:
    if not isinstance(pol.zdr, bool):
        raise ValueError("zero data retention must be on or off")
    if pol.data_collection not in ("allow", "deny"):
        raise ValueError("provider data collection must be allow or deny")
    if not isinstance(pol.ignore, tuple) or not all(
        isinstance(slug, str) and PROVIDER_SLUG.match(slug) for slug in pol.ignore
    ):
        raise ValueError(
            "each provider to avoid must be an OpenRouter provider name like 'z-ai': "
            "lower-case letters, digits and dashes"
        )


def _check_cap(cap: object) -> None:
    if cap is not None and (
        isinstance(cap, bool)
        or not isinstance(cap, int | float)
        or not math.isfinite(cap)
        or not 0 <= cap <= CAP_MAX_USD
    ):
        raise ValueError(f"the monthly limit must be between 0 and {CAP_MAX_USD:g} US dollars")


def _check_layers(layers: object) -> None:
    if not isinstance(layers, frozenset) or not layers <= READABLE_LAYERS:
        raise ValueError("a model may read only the own and external layers")


def _check(s: InterpretSettings) -> None:
    _check_points(s.points)
    _check_policy(s.policy)
    _check_cap(s.cap_usd)
    _check_layers(s.layers)


# --- the ops store ---------------------------------------------------------------------------

_UNTIL_SAVED = "until the settings are saved again"
DAMAGED_POINTS = f"the stored point settings are damaged, so every point is off {_UNTIL_SAVED}"
DAMAGED_POLICY = f"the stored provider policy is damaged, so every point is off {_UNTIL_SAVED}"
DAMAGED_CAP = f"the stored monthly limit is damaged, so nothing is sent {_UNTIL_SAVED}"
DAMAGED_LAYERS = f"the stored permitted layers are damaged, so no layer is read {_UNTIL_SAVED}"


class _Damaged(Exception):
    """A stored value that does not parse or would not pass `save_settings`."""


def _stored(ops: sqlite3.Connection) -> dict[str, str]:
    rows = ops.execute(
        "SELECT key, value FROM setting WHERE key LIKE 'interpret.%' OR key = ?", (K_EMBED_FROM,)
    ).fetchall()
    return {str(r["key"]): str(r["value"]) for r in rows}


def _decode(raw: str | None) -> Any:
    if raw is None:
        raise _Damaged
    return json.loads(raw)  # any error is turned into _Damaged by _parse


def _points(raw: str | None) -> dict[Point, PointSetting]:
    if raw is None:
        return dict(DEFAULTS)
    value = _decode(raw)
    if not isinstance(value, dict):
        raise _Damaged
    points = dict(DEFAULTS)  # a point added by a later release starts at its default
    for point in POINTS:
        if point not in value:
            continue
        v = value[point]
        # Every field save_settings writes must be there: a missing `enabled` never means on.
        if not isinstance(v, dict) or not {"model", "key_slot", "enabled"} <= v.keys():
            raise _Damaged
        points[point] = PointSetting(
            model=v["model"],
            key_slot=v["key_slot"],
            enabled=v["enabled"],
            scan_model=v.get("scan_model") if point == "read" else None,
        )
    try:
        _check_points(points)
    except ValueError:
        raise _Damaged from None
    return points


def _policy(raw: str | None) -> ProviderPolicy:
    if raw is None:
        return DEFAULT_POLICY
    value = _decode(raw)
    if not isinstance(value, dict) or set(value) != {"zdr", "data_collection", "ignore"}:
        raise _Damaged
    if not isinstance(value["ignore"], list):
        raise _Damaged
    policy = ProviderPolicy(
        zdr=value["zdr"], data_collection=value["data_collection"], ignore=tuple(value["ignore"])
    )
    try:
        _check_policy(policy)
    except ValueError:
        raise _Damaged from None
    return policy


def _cap(raw: str | None) -> float | None:
    value = None if raw is None else _decode(raw)
    try:
        _check_cap(value)
    except ValueError:
        raise _Damaged from None
    return None if value is None else float(value)


def _layers(raw: str | None) -> frozenset[Layer]:
    if raw is None:
        return DEFAULT_LAYERS
    value = _decode(raw)
    if not isinstance(value, list):
        raise _Damaged
    layers = frozenset(value)
    try:
        _check_layers(layers)
    except ValueError:
        raise _Damaged from None
    return cast(frozenset[Layer], layers)


def _parse[T](parse: Callable[[str | None], T], raw: str | None) -> T:
    """Run one setting's parser. Any exception at all (TypeError from an unhashable item,
    OverflowError from a huge number, RecursionError from deep nesting, ...) means that setting
    is damaged: no stored value can crash the worker."""
    try:
        return parse(raw)
    except Exception as e:
        raise _Damaged from e


_MOMENT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")


def is_moment(value: object) -> bool:
    """A UTC timestamp in the one form Clear stores: 2026-12-21T10:00:00.000000Z."""
    if not isinstance(value, str) or not _MOMENT.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")  # noqa: DTZ007 - the Z is literal
    except ValueError:
        return False
    return True


def load_settings(ops: sqlite3.Connection) -> InterpretSettings:
    """The settings as stored, with the defaults where unset.

    A damaged stored value is never acted on, and never replaced by a default that would send
    more: it fails closed (every point off, no layer read, or no cap) and is named in
    `damaged`, for the status and the settings read to show. Saving valid settings repairs it.
    """
    stored = _stored(ops)
    try:
        start = _parse(_decode, stored.get(K_FROM))
    except _Damaged:
        start = None
    if K_FROM not in stored:
        # Written by ops migration 0002 (pre-flight F10); a default here would move each load.
        raise RuntimeError("the ops store has not been migrated: interpret.from is missing")
    if not is_moment(start):
        # "" would make every item newer than it, so the held backlog would be read without
        # being queued (Task 7 M3): any value but a UTC timestamp reads nothing.
        raise RuntimeError("interpret.from is damaged: it is not a UTC timestamp")
    damaged: list[str] = []
    all_off = False
    try:
        points = _parse(_points, stored.get(K_POINTS))
    except _Damaged:
        damaged.append(DAMAGED_POINTS)
        points, all_off = dict(DEFAULTS), True
    try:
        policy = _parse(_policy, stored.get(K_POLICY))
    except _Damaged:
        damaged.append(DAMAGED_POLICY)
        policy, all_off = DEFAULT_POLICY, True
    try:
        cap = _parse(_cap, stored.get(K_CAP))
    except _Damaged:
        damaged.append(DAMAGED_CAP)
        cap = None  # no cap set: nothing is sent (NFR-9.1)
    try:
        layers = _parse(_layers, stored.get(K_LAYERS))
    except _Damaged:
        damaged.append(DAMAGED_LAYERS)
        layers = frozenset()
    if all_off:
        points = {p: replace(v, enabled=False) for p, v in points.items()}
    try:
        embed_from = _parse(_decode, stored.get(K_EMBED_FROM))
    except _Damaged:
        embed_from = None
    s = InterpretSettings(
        points=points,
        policy=policy,
        cap_usd=cap,
        layers=layers,
        interpret_from=start,
        embed_from=embed_from if is_moment(embed_from) else None,
        damaged=tuple(damaged),
    )
    _check(s)
    return s


def repair_interpret_from(ops: sqlite3.Connection, now: datetime) -> bool:
    """Set a missing or damaged `interpret.from` to `now`; a valid one is left as it is. The
    api runs this at each start, so restarting it is the repair the status names. `now` is the
    safe side: every item recorded before the repair is held until the owner queues it, and
    nothing already waiting or read changes. True if it was repaired."""
    with write_tx(ops):
        row = ops.execute("SELECT value FROM setting WHERE key = ?", (K_FROM,)).fetchone()
        if row is not None:
            try:
                if is_moment(json.loads(row["value"])):
                    return False
            except ValueError, RecursionError:
                pass
        ops.execute(
            "INSERT INTO setting (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (K_FROM, json.dumps(now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))),
        )
    return True


def ensure_embed_from(ops: sqlite3.Connection, now: datetime) -> bool:
    """Set `search.embed_from` to `now` if it is missing or damaged; a valid one stays. The api
    runs this at each start, so the first start of a Clear with the search index sets it. True
    if it was set. Damage is repaired to `now`, the safe side: earlier items wait for the owner."""
    with write_tx(ops):
        row = ops.execute("SELECT value FROM setting WHERE key = ?", (K_EMBED_FROM,)).fetchone()
        if row is not None:
            try:
                if is_moment(json.loads(row["value"])):
                    return False
            except ValueError, RecursionError:
                pass
        ops.execute(
            "INSERT INTO setting (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (K_EMBED_FROM, json.dumps(now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))),
        )
    return True


def save_settings(ops: sqlite3.Connection, s: InterpretSettings) -> None:
    """Validate and store every interpretation setting in one transaction. Refusals are
    ValueError with a plain sentence, and then nothing is written. The caller is the api.
    Every interpretation setting but `interpret.from` is rewritten, which repairs any damage."""
    _check(s)
    points = {
        p: {"model": v.model, "key_slot": v.key_slot, "enabled": v.enabled}
        | ({"scan_model": v.scan_model} if p == "read" else {})
        for p, v in ((p, s.points[p]) for p in POINTS)
    }
    policy = {
        "zdr": s.policy.zdr,
        "data_collection": s.policy.data_collection,
        "ignore": list(s.policy.ignore),
    }
    values = {
        K_POINTS: points,
        K_POLICY: policy,
        K_CAP: None if s.cap_usd is None else float(s.cap_usd),
        K_LAYERS: sorted(s.layers),
    }
    with write_tx(ops):
        row = ops.execute("SELECT value FROM setting WHERE key = ?", (K_FROM,)).fetchone()
        if row is None or json.loads(row["value"]) != s.interpret_from:
            raise ValueError(
                "the moment interpretation starts from is set once, when Clear is installed "
                "or upgraded, and cannot be changed; queue earlier items instead"
            )
        ops.executemany(
            "INSERT INTO setting (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            [(k, json.dumps(v)) for k, v in values.items()],
        )


# --- keys ------------------------------------------------------------------------------------


def _load_key(slot: KeySlot, root: Path) -> tuple[str | None, str | None]:
    """(key, None), or (None, a plain reason). The reason never holds any byte of the file."""
    try:
        raw = (root / KEY_FILES[slot]).read_bytes()
    except FileNotFoundError:
        raw = b""
    except OSError:  # unreadable by the worker's user, a folder, an I/O error
        return None, f"the {slot} key file cannot be read by Clear: check its permissions"
    try:
        key = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return None, f"the {slot} key file is not plain text"
    if not key:
        return None, f"there is no key in the {slot} slot"
    if not key.isprintable() or any(c.isspace() for c in key):
        return None, f"the {slot} key file must hold the key alone, on one line"
    return key, None


def read_key(slot: KeySlot, root: Path = Path("/run/secrets")) -> str | None:
    """The key in `slot`, stripped. An empty or missing file means no key (FR-19.6); so does
    one that cannot be read or is not a single line, with the reason from `key_problem`.

    Never raises, and the key is never put in a message, a log, ops or the audit log."""
    return _load_key(slot, root)[0]


def key_problem(slot: KeySlot, root: Path = Path("/run/secrets")) -> str | None:
    """Why `slot` has no usable key, as a plain sentence; None when it has one."""
    return _load_key(slot, root)[1]
