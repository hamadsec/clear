"""The models each key's account allows, and each key's state (Architecture 8.2).

`refresh_catalog` runs at worker start and then once a day. It reads GET /models/user with the
slot's key: the models the account's provider preferences, privacy settings and guardrails allow.
For the embed point's slot it also reads GET /embeddings/models, because /models/user leaves
embedding models out (pre-flight F18; OpenRouter embeddings docs, checked 2026-12-21). A point
whose model is not in its slot's catalog is "refused by the account", a normal, reported state.
"""

import json
import math
import sqlite3
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from clear.db import write_tx
from clear.interpret.settings import KeySlot

if TYPE_CHECKING:
    from clear.interpret.openrouter import OpenRouter


def allowed(ops: sqlite3.Connection, slot: KeySlot, model: str) -> sqlite3.Row | None:
    """The catalog row for `model` on `slot`, or None when the account does not allow it."""
    row: sqlite3.Row | None = ops.execute(
        "SELECT * FROM model_catalog WHERE key_slot = ? AND model = ?", (slot, model)
    ).fetchone()
    return row


def _price(value: object) -> float | None:
    """A listed per-token price ("0.000001"); None when it is missing or not a usable price."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    try:
        price = float(value)
    except ValueError:
        return None
    return price if math.isfinite(price) and price >= 0 else None


# The lightest effort first. "none" is never chosen: a model whose reasoning is mandatory
# refuses it (OpenRouter reasoning docs, checked 2026-12-26).
_EFFORTS = ("low", "minimal", "medium", "high", "xhigh", "max")


def _reasoning_effort(model: dict[str, Any], params: object) -> str | None:
    """The effort to send with a call to `model`, or None when it takes no reasoning control.

    A reasoning model left at its own default can spend every output token reasoning: GLM 5.3
    Flash defaults to "max" and used the whole derive budget on a short note (Task 12 step 7).
    The lightest effort the model lists is chosen; "low", the docs' common level, when the
    model list names none."""
    if not isinstance(params, list) or "reasoning" not in params:
        return None
    info = model.get("reasoning")
    efforts = info.get("supported_efforts") if isinstance(info, dict) else None
    if not isinstance(efforts, list):
        return "low"
    return next((e for e in _EFFORTS if e in efforts), "low")


def _row(slot: KeySlot, model: dict[str, Any], fetched_at: str) -> tuple[Any, ...] | None:
    mid = model.get("id")
    pricing = model.get("pricing")
    arch = model.get("architecture")
    params = model.get("supported_parameters")
    if not isinstance(mid, str) or not mid or not isinstance(pricing, dict):
        return None
    prompt, completion = _price(pricing.get("prompt")), _price(pricing.get("completion"))
    if prompt is None or completion is None:
        return None  # no estimate is possible, so the cap could not hold: treat as refused
    modalities = arch.get("input_modalities") if isinstance(arch, dict) else None
    if not isinstance(modalities, list):
        modalities = []
    modalities = [m for m in modalities if isinstance(m, str)]
    structured = isinstance(params, list) and "structured_outputs" in params
    effort = _reasoning_effort(model, params)
    return (
        slot,
        mid,
        prompt,
        completion,
        json.dumps(modalities),
        int(structured),
        fetched_at,
        effort,
    )


def _upsert_state(ops: sqlite3.Connection, slot: KeySlot, state: str, at: str) -> None:
    ops.execute(
        "INSERT INTO key_status (key_slot, state, checked_at) VALUES (?, ?, ?) "
        "ON CONFLICT (key_slot) DO UPDATE SET state = excluded.state, "
        "checked_at = excluded.checked_at",
        (slot, state, at),
    )


def _set_state(ops: sqlite3.Connection, slot: KeySlot, state: str) -> None:
    with write_tx(ops):
        _upsert_state(ops, slot, state, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))


def refresh_catalog(ops: sqlite3.Connection, slot: KeySlot, client: OpenRouter) -> None:
    """Replace `slot`'s catalog with what its account allows now, and record the key's state.

    No key: 'absent'. A 401: 'invalid' (set by the client). A 402: 'out_of_credit'. Any other
    failure: 'unreachable'. On a failure the last good list is kept."""
    from clear.interpret.openrouter import ModelError

    if client.key(slot) is None:
        _set_state(ops, slot, "absent")
        return
    try:
        models = client.list_models(slot)
        if client.settings.points["embed"].key_slot == slot:
            models += client.list_models(slot, embeddings=True)
    except ModelError as e:
        if e.kind not in ("key_invalid", "out_of_credit"):  # those the client has recorded
            _set_state(ops, slot, "absent" if e.kind == "no_key" else "unreachable")
        return
    fetched_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    rows = [r for r in (_row(slot, m, fetched_at) for m in models) if r is not None]
    with write_tx(ops):
        ops.execute("DELETE FROM model_catalog WHERE key_slot = ?", (slot,))
        ops.executemany(
            "INSERT OR REPLACE INTO model_catalog (key_slot, model, prompt_usd, completion_usd, "
            "input_modalities, structured_outputs, fetched_at, reasoning_effort) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        _upsert_state(ops, slot, "ok", fetched_at)
