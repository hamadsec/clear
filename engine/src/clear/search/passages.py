"""Passages: offsets into an item's base text, and the version of the base they were cut from.

A passage is never a copy of text. Anything shown or sent is cut from holdings.db at that moment
by `passage_text`, which returns None when the item or its reading is gone (FR-13.3).
"""

import hashlib
import sqlite3
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from clear.interpret.apply import current_readings
from clear.items import _SELECT, _VISIBLE, Item, _item

PASSAGE_TARGET = 1_000
PASSAGE_MAX = 1_200
PASSAGES_PER_ITEM_MAX = 1_000
ASK_EXCERPTS = 20  # passages sent to choose per tier; Task 3 imports it, the estimate uses it

# A break is looked for only past the middle of the target, so passages are not tiny.
_BREAK_FROM = PASSAGE_TARGET // 2
_SENTENCE_ENDS = ".!?؟۔"


def _break(window: str) -> int:
    """Where to end a passage inside `window` (PASSAGE_MAX long): just after the last paragraph
    break, else the last sentence end, else the last whitespace, else the whole window."""
    para = window.rfind("\n\n", _BREAK_FROM)
    if para >= 0:
        return para + 2
    for i in range(len(window) - 1, _BREAK_FROM - 1, -1):
        if window[i] in _SENTENCE_ENDS and (i + 1 == len(window) or window[i + 1].isspace()):
            return i + 1
    for i in range(len(window) - 1, _BREAK_FROM - 1, -1):
        if window[i].isspace():
            return i + 1
    return len(window)


def cut(text: str) -> list[tuple[int, int]]:
    """(start, end) offsets covering the text in order, each at most PASSAGE_MAX characters,
    at most PASSAGES_PER_ITEM_MAX of them; text past the last is not covered."""
    out: list[tuple[int, int]] = []
    pos = 0
    while pos < len(text) and len(out) < PASSAGES_PER_ITEM_MAX:
        if len(text) - pos <= PASSAGE_MAX:
            end = len(text)
        else:
            end = pos + _break(text[pos : pos + PASSAGE_MAX])
        out.append((pos, end))
        pos = end
    return out


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def version_of(layer: str, original: str, readings: list[str], proposals: list[str]) -> str:
    """The base version from its parts: `original` is the file's digest or the text's sha256."""
    parts = [layer, original, ",".join(sorted(readings)), ",".join(sorted(proposals))]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def base_version(holdings: sqlite3.Connection, item: Item) -> str:
    """sha256 of the item's layer, its original (digest, or sha256 of its text), its current
    reading ids and its applied proposal ids, each sorted. Any re-reading, reinterpretation,
    revert or layer move changes it."""
    original = item.artifact_digest or text_digest(item.text or "")
    readings = [r["id"] for r in current_readings(holdings, item.id)]
    proposals = [
        r[0]
        for r in holdings.execute(
            "SELECT id FROM proposal WHERE item_id = ? AND status = 'applied'", (item.id,)
        )
    ]
    return version_of(item.layer, original, readings, proposals)


def source_text(
    holdings: sqlite3.Connection, item_id: str, source: str, reading_id: str | None
) -> str | None:
    """The whole base text a passage is cut from; None if the item (visible, not locked) or
    the current reading is gone."""
    row = holdings.execute(
        "SELECT o.text FROM item i JOIN original o ON o.item_id = i.id "  # noqa: S608
        f"WHERE i.id = ? AND i.layer != 'locked' AND {_VISIBLE}",
        (item_id,),
    ).fetchone()
    if row is None:
        return None
    if source == "original":
        original: str | None = row[0]
        return original
    if source == "reading" and reading_id is not None:
        for r in current_readings(holdings, item_id):
            if r["id"] == reading_id:
                text: str = r["text"]
                return text
    return None


def passage_text(
    holdings: sqlite3.Connection,
    item_id: str,
    source: str,
    reading_id: str | None,
    start: int,
    end: int,
) -> str | None:
    """The passage's text, cut from base now; None if the item or reading is gone."""
    text = source_text(holdings, item_id, source, reading_id)
    if text is None or not 0 <= start < end <= len(text):
        return None
    return text[start:end]


# --- passages as read paths see them (Phase 4 Task 3) -------------------------------------------


@dataclass(frozen=True)
class PassageRef:
    """A passage row of index.db: where its text is in base, and the version it was cut from."""

    id: int
    item_id: str
    layer: str
    source: str
    reading_id: str | None
    start: int
    end: int
    base_version: str
    risk: bool  # its item had a sign of risk when indexed


def passage_refs(index: sqlite3.Connection, ids: Iterable[int]) -> dict[int, PassageRef]:
    """The passages of these ids that the index holds, with their items' risk flags."""
    out: dict[int, PassageRef] = {}
    for pid in dict.fromkeys(ids):
        row = index.execute(
            "SELECT p.id, p.item_id, p.layer, p.source, p.reading_id, p.start, p.end, "
            "p.base_version, coalesce(ii.risk, 1) FROM passage p "
            "LEFT JOIN indexed_item ii ON ii.item_id = p.item_id WHERE p.id = ?",
            (pid,),
        ).fetchone()
        if row is not None:
            out[pid] = PassageRef(
                int(row[0]), row[1], row[2], row[3], row[4], row[5], row[6], row[7], bool(row[8])
            )
    return out


@dataclass(frozen=True)
class Checked:
    text: str  # cut from base now
    item: Item
    reading_kind: str | None  # the reading's kind for a passage of a reading


def _risky(holdings: sqlite3.Connection, item_id: str) -> bool:
    return (
        holdings.execute(
            "SELECT 1 FROM item_flag WHERE item_id = ? AND kind = 'risk' LIMIT 1", (item_id,)
        ).fetchone()
        is not None
    )


def checked(
    holdings: sqlite3.Connection,
    ref: PassageRef,
    *,
    layers: Collection[str],
    date_from: str | None = None,
    date_to: str | None = None,
    risk_ok: bool = False,
) -> Checked | None:
    """The passage's text cut from base now, or None unless all of these hold (FR-13.3,
    Review Focus 1): the item is visible and not locked; its layer is the passage's and one of
    `layers`; it was captured in [date_from, date_to); it has no sign of risk (unless
    `risk_ok`: word search shows the owner their own record); and its base version is the one
    the passage was cut from, so nothing retracted, reverted, moved or re-read is ever shown."""
    row = holdings.execute(
        _SELECT + f" WHERE i.id = ? AND i.layer != 'locked' AND {_VISIBLE}",  # noqa: S608
        (ref.item_id,),
    ).fetchone()
    if row is None:
        return None
    item = _item(row)
    if item.layer != ref.layer or item.layer not in layers:
        return None
    if (date_from is not None and item.captured_at < date_from) or (
        date_to is not None and item.captured_at >= date_to
    ):
        return None
    if not risk_ok and (ref.risk or _risky(holdings, item.id)):
        return None
    if base_version(holdings, item) != ref.base_version:
        return None
    readings = current_readings(holdings, item.id) if ref.source == "reading" else []
    text: str | None = None
    kind: str | None = None
    if ref.source == "original":
        text = item.text
    elif ref.source == "reading":
        for r in readings:
            if r["id"] == ref.reading_id:
                text, kind = r["text"], r["kind"]
    if text is None or not 0 <= ref.start < ref.end <= len(text):
        return None
    return Checked(text[ref.start : ref.end], item, kind)
