"""Spend against the monthly cap (FR-19.7, NFR-9.1, owner decision D2).

Spend is the sum of `model_call.cost_usd` in the current calendar month of the install's time
zone. A call in flight already holds a row at its estimate (see `OpenRouter.call`), so it counts.
"""

import math
import sqlite3
from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

# Deliberately high: three characters per token is pessimistic for English and closer to right
# for Urdu. An image counts as 1,500 prompt tokens, audio as one token per 500 bytes.
CHARS_PER_TOKEN = 3
TOKENS_PER_IMAGE = 1500
AUDIO_BYTES_PER_TOKEN = 500


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def month_bounds(*, tz: str, now: datetime) -> tuple[str, str]:
    """The current calendar month in `tz`, as UTC stamps [start, end)."""
    zone = ZoneInfo(tz)
    local = now.astimezone(zone)
    start = datetime.combine(local.date().replace(day=1), time.min, tzinfo=zone)
    year, month = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    end = start.replace(year=year, month=month)
    return _stamp(start), _stamp(end)


def month_spent(ops: sqlite3.Connection, *, tz: str, now: datetime) -> float:
    """US dollars spent in the calendar month of `now`, in the install time zone `tz`."""
    start, end = month_bounds(tz=tz, now=now)
    row = ops.execute(
        "SELECT coalesce(sum(cost_usd), 0.0) FROM model_call WHERE at >= ? AND at < ?",
        (start, end),
    ).fetchone()
    return float(row[0])


def _price(row: sqlite3.Row, column: str) -> float:
    value = row[column]
    if value is None or not math.isfinite(value) or value < 0:
        raise ValueError(f"the catalog has no usable price for {row['model']}")
    return float(value)


def estimate_usd(
    row: sqlite3.Row, *, input_chars: int, images: int, audio_bytes: int, max_tokens: int
) -> float:
    """A deliberately high cost estimate for one call, from the model's catalog row."""
    prompt_tokens = (
        input_chars / CHARS_PER_TOKEN
        + images * TOKENS_PER_IMAGE
        + audio_bytes / AUDIO_BYTES_PER_TOKEN
    )
    return prompt_tokens * _price(row, "prompt_usd") + max_tokens * _price(row, "completion_usd")
