"""What reading a set of items would take and cost, before any of it is sent (owner decision D4).

`estimate` counts the items a worker would read, by plan, with their characters, PDF pages and
scanned pages, photos and audio bytes, and prices the calls each would need from the catalog
(`estimate_usd`, deliberately high). The low end of the range is a third of it. It sends
nothing and writes nothing: this module has no client, and it opens no transaction.

PDFs and Word files are read by code in the capped child (`pdf_text`, `docx_read`), as the
worker would. A reading's text is not known before it is made, so each reading is priced as
followed by the derive chunks of the most text it can return.

`--actions` (Phase 5, D1) prices the items `queue_for_actions` would queue: each is derived
again from what it already holds, its text or its current readings, so only derive calls are
priced; nothing is read again.
"""

import sqlite3
from dataclasses import dataclass, field
from typing import Literal

from clear.artifacts import ArtifactStore
from clear.interpret import prompts
from clear.interpret.apply import current_readings
from clear.interpret.catalog import allowed
from clear.interpret.points import (
    DERIVE_MAX_TOKENS,
    READING_MAX_TOKENS,
    SCAN_MAX_PAGES,
    SEND_MAX_BYTES,
    chunks,
    scan_max_tokens,
)
from clear.interpret.queue import select_failed, select_for_actions
from clear.interpret.readers import NotReadable, docx_read, pdf_text, plan_for
from clear.interpret.settings import READABLE_LAYERS, InterpretSettings, Point, load_settings
from clear.interpret.spend import CHARS_PER_TOKEN, estimate_usd
from clear.items import _SELECT, _VISIBLE, Item, _item

LOW_SHARE = 1 / 3
# The most text one reading of a photo or a recording can come back with, priced as one derive
# chunk; a scanned PDF's, as the chunks its page budget would need.
READING_CHARS = READING_MAX_TOKENS * CHARS_PER_TOKEN

Plan = Literal["derive_text", "pdf", "docx", "read_image", "transcribe", "nothing"]


@dataclass
class Estimate:
    items: int = 0
    by_plan: dict[str, int] = field(default_factory=dict)
    characters: int = 0  # text read by code: notes, PDF text, Word text
    pdf_pages: int = 0
    scanned_pages: int = 0
    images: int = 0
    audio_bytes: int = 0
    not_readable: int = 0  # code could not read it, or it is too large to send
    left_out_too_long: int = 0  # --failed: scans too long to read in one call, not counted
    calls: int = 0
    usd_high: float = 0.0
    usd_low: float = 0.0
    unpriced: tuple[str, ...] = ()


class _Pricer:
    def __init__(self, ops: sqlite3.Connection, s: InterpretSettings, e: Estimate) -> None:
        self.ops, self.s, self.e = ops, s, e
        self.unpriced: list[str] = []

    def call(
        self,
        point: Point,
        *,
        input_chars: int,
        images: int = 0,
        audio_bytes: int = 0,
        max_tokens: int,
        scan: bool = False,
    ) -> None:
        ps = self.s.points[point]
        if not ps.enabled:
            return  # a switched-off point sends nothing
        model = (ps.scan_model or ps.model) if scan else ps.model
        self.e.calls += 1
        row = allowed(self.ops, ps.key_slot, model)
        try:
            if row is None:
                raise ValueError
            usd = estimate_usd(
                row,
                input_chars=input_chars,
                images=images,
                audio_bytes=audio_bytes,
                max_tokens=max_tokens,
            )
        except ValueError:
            note = f"{point}: {model} is not in the list of allowed models"
            if row is not None:
                note = f"{point}: {model} has no usable price in the list of allowed models"
            if note not in self.unpriced:
                self.unpriced.append(note)
            return
        self.e.usd_high += usd

    def derive(self, text: str, captured_at: str) -> None:
        for _, piece in chunks(text):
            if piece.strip():
                chars = len(prompts.DERIVE_PROMPT) + len(prompts.derive_user(piece, captured_at))
                self.call("derive", input_chars=chars, max_tokens=DERIVE_MAX_TOKENS)

    def reading(
        self,
        point: Point,
        what: str,
        prompt: str,
        *,
        images: int = 0,
        audio_bytes: int = 0,
        scan: bool = False,
        max_tokens: int = READING_MAX_TOKENS,
    ) -> None:
        self.call(
            point,
            input_chars=len(prompts.reading_text(prompt, what)),
            images=images,
            audio_bytes=audio_bytes,
            max_tokens=max_tokens,
            scan=scan,
        )


def _selected(
    holdings: sqlite3.Connection, s: InterpretSettings, *, held: bool, batch_id: str | None
) -> list[Item]:
    """The items a worker would read: waiting (or new since interpretation started), or held
    (or recorded before it), of a permitted layer, visible, never locked. Read only: the state
    rows a worker cycle adds are not written here."""
    layers = sorted(s.layers & READABLE_LAYERS)
    if not layers:
        return []
    marks = ",".join("?" * len(layers))
    status, side = ("held", "<") if held else ("waiting", ">=")
    sql = (
        f"{_SELECT} LEFT JOIN interpret_state st ON st.item_id = i.id "
        f"WHERE {_VISIBLE} AND i.layer IN ({marks}) AND i.layer != 'locked' "
        f"AND (st.status = ? OR (st.item_id IS NULL AND i.recorded_at {side} ?))"
    )
    args: list[str] = [*layers, status, s.interpret_from]
    if batch_id is not None:
        sql += " AND i.import_batch_id = ?"
        args.append(batch_id)
    rows = holdings.execute(sql + " ORDER BY i.recorded_at DESC, i.id DESC", args).fetchall()
    return [_item(r) for r in rows]


def _failed_items(holdings: sqlite3.Connection, s: InterpretSettings, e: Estimate) -> list[Item]:
    """The items `queue_failed` would queue, newest first; the ones it leaves out are counted
    in `e`. Read only."""
    chosen = select_failed(holdings, s)
    e.left_out_too_long = len(chosen.skipped_at_largest_budget)
    return _items(holdings, chosen.item_ids)


def _items(holdings: sqlite3.Connection, ids: tuple[str, ...]) -> list[Item]:
    """The items of `ids`, newest first. Read only."""
    items: list[Item] = []
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        marks = ",".join("?" * len(part))
        rows = holdings.execute(f"{_SELECT} WHERE i.id IN ({marks})", part).fetchall()  # noqa: S608
        items.extend(_item(r) for r in rows)
    items.sort(key=lambda i: (i.recorded_at, i.id), reverse=True)
    return items


def estimate(
    holdings: sqlite3.Connection,
    artifacts: ArtifactStore,
    ops: sqlite3.Connection,
    *,
    held: bool = False,
    batch_id: str | None = None,
    failed: bool = False,
    actions: bool = False,
) -> Estimate:
    """Count and price the waiting items, the held ones (of one import batch, if given), the
    failed and rejected ones `queue_failed` would queue, or the ones `queue_for_actions` would
    queue: exactly one of held / failed / actions / none (the waiting items)."""
    if failed and (held or batch_id is not None):
        raise ValueError("failed items are estimated on their own: not with held or a batch")
    if actions and (held or failed or batch_id is not None):
        raise ValueError("actions are estimated on their own: not with held, failed or a batch")
    if batch_id is not None and not held:
        raise ValueError("a batch is estimated among the held items: give --held with it")
    s = load_settings(ops)
    e = Estimate()
    price = _Pricer(ops, s, e)
    if actions:
        chosen = _items(holdings, select_for_actions(holdings, s))
    elif failed:
        chosen = _failed_items(holdings, s, e)
    else:
        chosen = _selected(holdings, s, held=held, batch_id=batch_id)
    for item in chosen:
        plan, _ = plan_for(item)
        e.items += 1
        e.by_plan[plan] = e.by_plan.get(plan, 0) + 1
        try:
            if actions:
                _again(holdings, item, plan, artifacts, e, price)
            else:
                _one(item, plan, artifacts, e, price)
        except NotReadable:
            e.not_readable += 1
    e.usd_low = e.usd_high * LOW_SHARE
    e.unpriced = tuple(price.unpriced)
    return e


def _again(
    holdings: sqlite3.Connection,
    item: Item,
    plan: str,
    artifacts: ArtifactStore,
    e: Estimate,
    price: _Pricer,
) -> None:
    """One item derived again as step 'derive' does it (`loop._Job._this_pass`): a note's own
    text, or the newest current reading of each kind. An item with no current reading would be
    read again, and is priced so."""
    if plan == "derive_text":
        _one(item, plan, artifacts, e, price)
        return
    newest: dict[str, sqlite3.Row] = {}
    for r in current_readings(holdings, item.id):
        newest[str(r["kind"])] = r
    if not newest:
        _one(item, plan, artifacts, e, price)
        return
    for r in sorted(newest.values(), key=lambda r: (r["created_at"], r["id"])):
        text = str(r["text"])
        e.characters += len(text)
        price.derive(text, item.captured_at)


def _one(item: Item, plan: str, artifacts: ArtifactStore, e: Estimate, price: _Pricer) -> None:
    if plan == "nothing":
        return
    if plan == "derive_text":
        text = item.text or ""
        e.characters += len(text)
        price.derive(text, item.captured_at)
        return
    if item.artifact_digest is None or not artifacts.path(item.artifact_digest).is_file():
        raise NotReadable("the stored file is missing")
    path = artifacts.path(item.artifact_digest)
    if plan == "pdf":
        pdf = pdf_text(path)
        e.pdf_pages += pdf.pages
        e.scanned_pages += pdf.scanned_pages
        e.characters += len(pdf.text)
        if pdf.text.strip():
            price.derive(pdf.text, item.captured_at)
        if pdf.scanned_pages > 0 and pdf.pages <= SCAN_MAX_PAGES:  # a longer one is never sent
            if item.byte_size > SEND_MAX_BYTES:
                raise NotReadable("too large to send")
            budget = scan_max_tokens(pdf.pages)
            price.reading(
                "read",
                "document",
                prompts.READ_PROMPT,
                images=pdf.pages,
                scan=True,
                max_tokens=budget,
            )
            price.derive("x" * (budget * CHARS_PER_TOKEN), item.captured_at)
        return
    if plan == "docx":
        text, _ = docx_read(path)
        e.characters += len(text)
        price.derive(text, item.captured_at)
        return
    if item.byte_size > SEND_MAX_BYTES:
        raise NotReadable("too large to send")
    if plan == "read_image":
        e.images += 1
        price.reading("read", "image", prompts.READ_PROMPT, images=1)
    else:  # transcribe
        e.audio_bytes += item.byte_size
        price.reading(
            "transcribe", "recording", prompts.TRANSCRIBE_PROMPT, audio_bytes=item.byte_size
        )
    price.derive("x" * READING_CHARS, item.captured_at)
