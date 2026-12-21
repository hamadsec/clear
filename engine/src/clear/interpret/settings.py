"""Model settings per point, the provider policy, the monthly cap, permitted layers, key slots.

Settings live in ops.db `setting` as JSON. The api writes them with `save_settings`; the worker
only reads them, once per cycle. The keys are Docker secrets mounted into the worker alone.
"""

import json
import math
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast, get_args

from clear.db import write_tx

Point = Literal["derive", "choose", "read", "transcribe", "embed"]
KeySlot = Literal["main", "second"]
Layer = Literal["own", "external"]

POINTS: tuple[Point, ...] = get_args(Point)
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


def _check(s: InterpretSettings) -> None:
    if not isinstance(s.points, dict) or set(s.points) != set(POINTS):
        raise ValueError(f"settings are needed for every point: {', '.join(POINTS)}")
    for point in POINTS:
        p = s.points[point]
        if not isinstance(p, PointSetting):
            raise ValueError(f"the setting for point {point} is not a point setting")
        _check_point(point, p)
    pol = s.policy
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
    cap = s.cap_usd
    if cap is not None and (
        isinstance(cap, bool)
        or not isinstance(cap, int | float)
        or not math.isfinite(cap)
        or not 0 <= cap <= CAP_MAX_USD
    ):
        raise ValueError(f"the monthly limit must be between 0 and {CAP_MAX_USD:g} US dollars")
    if not isinstance(s.layers, frozenset) or not s.layers <= READABLE_LAYERS:
        raise ValueError("a model may read only the own and external layers")


# --- the ops store ---------------------------------------------------------------------------


def _stored(ops: sqlite3.Connection) -> dict[str, Any]:
    rows = ops.execute("SELECT key, value FROM setting WHERE key LIKE 'interpret.%'").fetchall()
    return {str(r["key"]): json.loads(r["value"]) for r in rows}


def _point(point: Point, raw: object) -> PointSetting:
    default = DEFAULTS[point]
    if not isinstance(raw, dict):
        raise ValueError(f"the stored setting for point {point} is damaged")
    return PointSetting(
        model=raw.get("model", default.model),
        key_slot=raw.get("key_slot", default.key_slot),
        enabled=raw.get("enabled", default.enabled),
        scan_model=raw.get("scan_model", default.scan_model) if point == "read" else None,
    )


def load_settings(ops: sqlite3.Connection) -> InterpretSettings:
    """The settings as stored, with the defaults where unset. Raises ValueError if a stored
    value would not pass `save_settings`, so a damaged setting is never acted on."""
    stored = _stored(ops)
    start = stored.get(K_FROM)
    if not isinstance(start, str):
        # Written by ops migration 0002 (pre-flight F10); a default here would move each load.
        raise RuntimeError("the ops store has not been migrated: interpret.from is missing")
    raw_points = stored.get(K_POINTS, {})
    raw_points = raw_points if isinstance(raw_points, dict) else {}
    points = {p: _point(p, raw_points[p]) if p in raw_points else DEFAULTS[p] for p in POINTS}
    raw_policy = stored.get(K_POLICY)
    if raw_policy is None:
        policy = DEFAULT_POLICY
    elif isinstance(raw_policy, dict) and isinstance(raw_policy.get("ignore"), list):
        policy = ProviderPolicy(
            zdr=raw_policy.get("zdr", DEFAULT_POLICY.zdr),
            data_collection=raw_policy.get("data_collection", DEFAULT_POLICY.data_collection),
            ignore=tuple(raw_policy["ignore"]),
        )
    else:
        raise ValueError("the stored provider policy is damaged")
    raw_layers = stored.get(K_LAYERS)
    if raw_layers is None:
        layers = DEFAULT_LAYERS
    elif isinstance(raw_layers, list):
        layers = cast(frozenset[Layer], frozenset(raw_layers))  # checked below
    else:
        raise ValueError("the stored permitted layers are damaged")
    s = InterpretSettings(
        points=points,
        policy=policy,
        cap_usd=stored.get(K_CAP),
        layers=layers,
        interpret_from=start,
    )
    _check(s)
    return s


def save_settings(ops: sqlite3.Connection, s: InterpretSettings) -> None:
    """Validate and store every interpretation setting in one transaction. Refusals are
    ValueError with a plain sentence, and then nothing is written. The caller is the api."""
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


def read_key(slot: KeySlot, root: Path = Path("/run/secrets")) -> str | None:
    """The key in `slot`, stripped; an empty or missing file means no key (FR-19.6).

    The key is never put in an error message, a log, ops or the audit log."""
    try:
        raw = (root / KEY_FILES[slot]).read_bytes()
    except FileNotFoundError:
        return None
    try:
        key = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise ValueError(f"the {slot} key file is not plain text") from None
    if not key:
        return None
    if not key.isprintable() or any(c.isspace() for c in key):
        raise ValueError(f"the {slot} key file must hold the key alone, on one line")
    return key
