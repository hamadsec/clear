"""Proposals checked by code and applied in one write transaction (CON-5.11 to CON-5.14).

A model proposes; this module decides. `check` holds the rules: every quote must be found in
the text the model was given, exactly (after Unicode NFC and white-space folding), and every
value must pass its type's rule. One failure rejects the whole proposal; nothing is repaired.
`apply_proposal` then writes facts, flags and change rows in one `write_tx`, for one visible,
unlocked item only.

A sign of risk is never lost (FR-16.8): a `flag_risk` raises the item's risk flag even when a
rule rejects its proposal; `record_bad_proposal` and `record_risk` do the same for a reply
outside the vocabulary and for one cut short.

The audit log gets identifiers only: one attempt line before each transaction (pre-flight F22),
never a quote, value or reason.
"""

import json
import re
import sqlite3
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Literal, cast

from clear.audit import AuditLog
from clear.db import write_tx
from clear.interpret.openrouter import Reply
from clear.interpret.points import BadProposal, risk_in_data
from clear.interpret.schemas import (
    VOCABULARY,
    AddFact,
    DeriveProposal,
    FlagInstructionAttempt,
    FlagRisk,
)
from clear.items import _VISIBLE  # the one rule for which items readers may see

AUDIT_ACTOR = "worker"
PURPOSE = "interpret"
MAX_OPERATIONS = 200
VALUE_MAX = 300
NOT_FOUND = "quote not found in the content"
REVERTED = "reverted by the owner"
UNDONE = "interpretation undone by the owner"

Outcome = Literal["applied", "rejected", "superseded", "reverted", "item_gone"]
Op = AddFact | FlagInstructionAttempt | FlagRisk


@dataclass(frozen=True)
class Located:
    op: Op  # an add_fact carries the values that will be stored (code's parse beats the model)
    start: int  # absolute in the item's text (original or reading)
    end: int


class Rejected(Exception):
    """A proposal that breaks a rule. `reason` is a fixed sentence, never content."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# --- finding a quote -------------------------------------------------------------------------

# A run of combining marks longer than this is cut into pieces. Normal text never has one; a
# hostile one is bounded, and at worst a quote across it is not found (a rejection).
_SEGMENT_MAX = 32


Folded = tuple[str, list[int], list[int]]


def _folded(text: str) -> Folded:
    """`text` in NFC with every run of white space as one space, and for each character of
    that the [start, end) in `text` it came from.

    NFC is taken piece by piece: a piece is a starter with the marks after it, and a new piece
    begins only where normalising the two together changes nothing. A starter blocks any
    composition across it, so the pieces' NFC is the whole text's NFC."""
    chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []

    def emit(piece: str, at: int, to: int) -> None:
        for ch in unicodedata.normalize("NFC", piece):
            if ch.isspace():
                if chars and chars[-1] == " " and ends[-1] == at:
                    ends[-1] = to
                    continue
                ch = " "
            chars.append(ch)
            starts.append(at)
            ends.append(to)

    i, n = 0, len(text)
    while i < n:
        j = i + 1
        nfc = unicodedata.normalize("NFC", text[i:j])
        while j < n and j - i < _SEGMENT_MAX:
            c = text[j]
            joined = unicodedata.normalize("NFC", text[i : j + 1])
            if unicodedata.combining(c) == 0 and joined == nfc + unicodedata.normalize("NFC", c):
                break
            nfc, j = joined, j + 1
        emit(text[i:j], i, j)
        i = j
    return "".join(chars), starts, ends


def _norm(text: str) -> str:
    """NFC, white space folded to single spaces, and trimmed."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def locate(source: str, quote: str, occurrence: int) -> tuple[int, int]:
    """[start, end) in `source` of the `occurrence`-th (from 1, not overlapping) exact match of
    `quote`, both compared in NFC with white space folded; case is kept. The span found must
    fold to exactly the quote, so a match that begins or ends inside a composed letter fails.
    Raises Rejected: no fuzzy match, no repair (Review Focus 5)."""
    return _locate(source, _folded(source), quote, occurrence)


def _locate(source: str, folding: Folded, quote: str, occurrence: int) -> tuple[int, int]:
    q = _norm(quote)
    if not q or occurrence < 1:
        raise Rejected(NOT_FOUND)
    folded, starts, ends = folding
    pos, at = -1, 0
    for _ in range(occurrence):
        pos = folded.find(q, at)
        if pos < 0:
            raise Rejected(NOT_FOUND)
        at = pos + len(q)
    start, end = starts[pos], ends[pos + len(q) - 1]
    if _norm(source[start:end]) != q:
        raise Rejected(NOT_FOUND)
    return start, end


# --- code's own parse of a date or an amount -------------------------------------------------

_EN_MONTHS = (
    "january february march april may june july august september october november december"
).split()
_FI_MONTHS = (
    "tammikuu helmikuu maaliskuu huhtikuu toukokuu kesäkuu "
    "heinäkuu elokuu syyskuu lokakuu marraskuu joulukuu"
).split()
_MONTH = {name: n for n, name in enumerate(_EN_MONTHS, 1)}
_MONTH |= {name: n for n, name in enumerate(_FI_MONTHS, 1)}
_MONTH |= {name + "ta": n for n, name in enumerate(_FI_MONTHS, 1)}  # 3. tammikuuta 2027

_D_M_Y = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")
_D_M = re.compile(r"(\d{1,2})\.(\d{1,2})\.")
_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_D_MONTH_Y = re.compile(r"(\d{1,2})\.? ([^\W\d_]+) (\d{4})")

_MIN_DAY, _MAX_DAY = date(1900, 1, 1), date(2100, 12, 31)


def _day(y: int, m: int, d: int) -> str | None:
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return None


def _iso_or_none(value: str | None) -> str | None:
    """A model's `iso_date` as a real calendar date in range, or None."""
    m = _ISO.fullmatch(value or "")
    if m is None:
        return None
    got = _day(int(m[1]), int(m[2]), int(m[3]))
    return got if got is not None and _MIN_DAY.isoformat() <= got <= _MAX_DAY.isoformat() else None


def _parse_date(quote: str, model_iso: str | None) -> tuple[bool, str | None]:
    """(whether the quote is wholly one of the known forms, its date or None if that is no
    real day). A day and month alone ('3.1.') take the year of the model's own valid
    `iso_date`, the one part code cannot know without the capture time; without one, the
    quote is left to the model's `iso_date` rule."""
    if m := _D_M_Y.fullmatch(quote):
        return True, _day(int(m[3]), int(m[2]), int(m[1]))
    if m := _ISO.fullmatch(quote):
        return True, _day(int(m[1]), int(m[2]), int(m[3]))
    if (m := _D_MONTH_Y.fullmatch(quote)) and (month := _MONTH.get(m[2].casefold())):
        return True, _day(int(m[3]), month, int(m[1]))
    if (m := _D_M.fullmatch(quote)) and (year := _iso_or_none(model_iso)):
        return True, _day(int(year[:4]), int(m[2]), int(m[1]))
    return False, None


_SIGN = r"(-?)"
_FI_NUMBER = r"(\d{1,3}(?: \d{3})+|\d+)(?:,(\d{1,4}))?"  # 1 234,50
_EN_NUMBER = r"(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,4}))?"  # 1,234.50
_CURRENCY = r"(€|[A-Z]{3})"
_AMOUNT_FORMS = (
    re.compile(_SIGN + _FI_NUMBER + r" ?" + _CURRENCY),  # 1 234,50 €
    re.compile(_SIGN + r"€ ?" + _EN_NUMBER),  # €1,234.50
    re.compile(_SIGN + _EN_NUMBER + r" ?" + _CURRENCY),  # 1234.50 EUR
)


def _parse_amount(quote: str) -> tuple[str, str] | None:
    """(amount, currency) by code, or None. A quote two forms read differently ('1,234 EUR':
    1.234 in Finnish, 1234 in English) is not parsed: code does not guess."""
    found: set[tuple[str, str]] = set()
    for n, form in enumerate(_AMOUNT_FORMS):
        m = form.fullmatch(quote)
        if m is None:
            continue
        sign, whole, frac = m[1], m[2], m[3]
        currency = "EUR" if n == 1 else m[4]
        digits = whole.replace(" ", "").replace(",", "")
        amount = sign + digits + (f".{frac}" if frac else "")
        found.add((amount, "EUR" if currency == "€" else currency))
    return found.pop() if len(found) == 1 else None


# --- the rules -------------------------------------------------------------------------------

_AMOUNT = re.compile(r"-?\d{1,12}(\.\d{1,4})?")
_CURRENCY_CODE = re.compile(r"[A-Z]{3}")


def _fact(op: AddFact, words: str) -> AddFact:
    """The fact as it will be stored: code's parse in place of the model's where it has one,
    and then the quote's own words as the value. Raises Rejected on a rule broken."""
    quote = _norm(words)
    update: dict[str, str | None] = {}
    if op.type in ("person", "place"):
        if not _norm(op.value) or _norm(op.value).casefold() not in quote.casefold():
            raise Rejected(f"a {op.type}'s value is not in its quote")
    elif op.type == "date":
        matched, parsed = _parse_date(quote, op.iso_date)
        if matched:
            update = {"iso_date": parsed, "value": words}
        if _iso_or_none(parsed if matched else op.iso_date) is None:
            raise Rejected("a date needs a real calendar date between 1900 and 2100")
    elif op.type == "amount":
        code = _parse_amount(quote)
        if code is not None:
            update = {"amount": code[0], "currency": code[1], "value": words}
        amount, currency = code or (op.amount, op.currency)
        if amount is None or _AMOUNT.fullmatch(amount) is None:
            raise Rejected("an amount must be a decimal number")
        if currency is not None and _CURRENCY_CODE.fullmatch(currency) is None:
            raise Rejected("a currency must be three capital letters")
    value = update.get("value") or op.value
    if not value.strip():
        raise Rejected("a fact's value is empty")
    if len(value) > VALUE_MAX:
        raise Rejected(f"a fact's value is longer than {VALUE_MAX} characters")
    return op.model_copy(update=update) if update else op


def check(p: DeriveProposal, *, source: str, offset: int) -> list[Located]:
    """Every operation located and checked, or Rejected for the first that breaks a rule
    (CON-5.11). `source` is the text exactly as the model was given it; `offset` is where it
    begins in the item's text, so the spans returned are absolute. The shape is Pydantic's."""
    if len(p.operations) > MAX_OPERATIONS:
        raise Rejected(f"more than {MAX_OPERATIONS} operations")
    folding = _folded(source)  # once: up to 200 quotes are looked for in it
    out: list[Located] = []
    seen: set[tuple[str, str, int, int]] = set()
    for n, op in enumerate(p.operations, 1):
        try:
            occurrence = op.occurrence if isinstance(op, AddFact) else 1
            start, end = _locate(source, folding, op.quote, occurrence)
            if isinstance(op, AddFact):
                op = _fact(op, source[start:end])
                key = (op.type, op.value, start, end)
                if key in seen:
                    raise Rejected("the same fact is proposed twice")
                seen.add(key)
        except Rejected as e:
            raise Rejected(f"operation {n}: {e.reason}") from None
        out.append(Located(op, offset + start, offset + end))
    return out


# --- writing ---------------------------------------------------------------------------------


def _item_text(conn: sqlite3.Connection, item_id: str) -> tuple[bool, str | None]:
    """(whether interpretation may write for the item, its original text). An item that is
    gone, pending in an import, or locked is not one: nothing is written for it."""
    row = conn.execute(
        "SELECT i.layer, o.text FROM item i JOIN original o ON o.item_id = i.id "  # noqa: S608
        f"WHERE i.id = ? AND {_VISIBLE}",
        (item_id,),
    ).fetchone()
    if row is None or row["layer"] == "locked":
        return False, None
    return True, row["text"]


def _check_source(
    conn: sqlite3.Connection,
    *,
    item_id: str,
    reading_id: str | None,
    text: str | None,
    source: str,
    offset: int,
) -> None:
    """The text the model was given must be this item's own text (or its reading's) at
    `offset`: a proposal can only ever point into its own item. A mismatch is a caller bug."""
    if reading_id is not None:
        row = conn.execute(
            "SELECT text FROM reading WHERE id = ? AND item_id = ?", (reading_id, item_id)
        ).fetchone()
        if row is None:
            raise ValueError("the reading is not this item's")
        text = row["text"]
    if text is None or offset < 0 or text[offset : offset + len(source)] != source or not source:
        raise ValueError("the source is not the item's text at that offset")


def _change(
    conn: sqlite3.Connection,
    *,
    actor: str,
    op: str,
    item_id: str,
    mechanism: Literal["code", "judgement"],
    proposal_id: str | None,
) -> None:
    conn.execute(
        "INSERT INTO change (id, at, actor, op, item_id, mechanism, proposal_id, digest) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
        (str(uuid.uuid7()), _now(), actor, op, item_id, mechanism, proposal_id),
    )


def _flag(
    conn: sqlite3.Connection,
    item_id: str,
    kind: Literal["risk", "instruction_attempt"],
    proposal_id: str | None,
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO item_flag (item_id, kind, source, proposal_id, at) "
        "VALUES (?, ?, 'derive', ?, ?)",
        (item_id, kind, proposal_id, _now()),
    )


def _insert_proposal(
    conn: sqlite3.Connection,
    *,
    proposal_id: str,
    item_id: str,
    reading_id: str | None,
    chunk: int,
    reply: Reply,
    status: Literal["applied", "rejected"],
    reason: str | None,
    language: str | None,
) -> None:
    conn.execute(
        "INSERT INTO proposal (id, item_id, vocabulary, chunk, reading_id, model, provider, "
        "created_at, status, reason, language, body) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            proposal_id,
            item_id,
            VOCABULARY,
            chunk,
            reading_id,
            reply.model,
            reply.provider,
            _now(),
            status,
            reason,
            language,
            json.dumps(reply.data, ensure_ascii=False),
        ),
    )


def _stored(conn: sqlite3.Connection, proposal_id: str) -> Outcome | None:
    row = conn.execute("SELECT status FROM proposal WHERE id = ?", (proposal_id,)).fetchone()
    return None if row is None else cast(Outcome, row["status"])


def apply_proposal(
    conn: sqlite3.Connection,
    audit: AuditLog,
    *,
    proposal_id: str,
    item_id: str,
    reading_id: str | None,
    chunk: int,
    p: DeriveProposal,
    reply: Reply,
    source: str,
    offset: int,
    supersede_before: bool = False,
    keep_reading_ids: frozenset[str] = frozenset(),
) -> Outcome:
    """Check `p` against `source` (the chunk as sent, at `offset` in the item's text or in
    reading `reading_id`) and write it, whole or not at all, in one `write_tx`.

    - The item gone, pending in an import, or locked: "item_gone", nothing written.
    - `proposal_id` already stored: its status, unchanged (CON-5.12).
    - Rejected by a rule: a `rejected` proposal with its reason and no fact; a `flag_risk` in
      it still raises the item's risk flag (FR-16.8).
    - Otherwise "applied": if `supersede_before`, the item's earlier interpretation is first
      superseded (pre-flight F8), keeping `keep_reading_ids` and this proposal's reading; then
      each fact with a `change` row (judgement, this proposal), and each flag.

    The audit line is appended first, as an attempt, outside the holdings transaction."""
    audit.append(actor=AUDIT_ACTOR, purpose=PURPOSE, op="interpret.apply", item_id=item_id)
    try:
        located, reason = check(p, source=source, offset=offset), None
    except Rejected as e:
        located, reason = [], e.reason
    with write_tx(conn):
        ok, text = _item_text(conn, item_id)
        if not ok:
            return "item_gone"
        if (status := _stored(conn, proposal_id)) is not None:
            return status
        _check_source(
            conn, item_id=item_id, reading_id=reading_id, text=text, source=source, offset=offset
        )
        if reason is not None:
            _insert_proposal(
                conn,
                proposal_id=proposal_id,
                item_id=item_id,
                reading_id=reading_id,
                chunk=chunk,
                reply=reply,
                status="rejected",
                reason=reason,
                language=p.language,
            )
            if any(isinstance(op, FlagRisk) for op in p.operations):
                _flag(conn, item_id, "risk", proposal_id)
            return "rejected"
        if supersede_before:
            keep = keep_reading_ids | ({reading_id} if reading_id else set())
            supersede(conn, item_id, keep_reading_ids=frozenset(keep))
        _insert_proposal(
            conn,
            proposal_id=proposal_id,
            item_id=item_id,
            reading_id=reading_id,
            chunk=chunk,
            reply=reply,
            status="applied",
            reason=None,
            language=p.language,
        )
        now = _now()
        for loc in located:
            op = loc.op
            if isinstance(op, FlagRisk):
                _flag(conn, item_id, "risk", proposal_id)
                continue
            if isinstance(op, FlagInstructionAttempt):
                _flag(conn, item_id, "instruction_attempt", proposal_id)
                continue
            conn.execute(
                "INSERT INTO fact (id, item_id, proposal_id, reading_id, type, value, iso_date, "
                "amount, currency, span_start, span_end, confidence, language, model, "
                "derived_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(uuid.uuid7()),
                    item_id,
                    proposal_id,
                    reading_id,
                    op.type,
                    op.value,
                    op.iso_date,
                    op.amount,
                    op.currency,
                    loc.start,
                    loc.end,
                    op.confidence,
                    op.language,
                    reply.model,
                    now,
                ),
            )
            _change(
                conn,
                actor=AUDIT_ACTOR,
                op="interpret.fact",
                item_id=item_id,
                mechanism="judgement",
                proposal_id=proposal_id,
            )
    return "applied"


def record_bad_proposal(
    conn: sqlite3.Connection,
    audit: AuditLog,
    *,
    proposal_id: str,
    item_id: str,
    reading_id: str | None,
    chunk: int,
    bad: BadProposal,
) -> Outcome:
    """A derive reply outside the vocabulary (pre-flight F4): a `rejected` proposal whose body
    is the raw reply and whose reason is `bad.reason` (a field path, never a value), and the
    item's risk flag if `bad.risk_quotes` holds any (FR-16.8). Idempotent like apply."""
    audit.append(actor=AUDIT_ACTOR, purpose=PURPOSE, op="interpret.apply", item_id=item_id)
    with write_tx(conn):
        ok, _ = _item_text(conn, item_id)
        if not ok:
            return "item_gone"
        if (status := _stored(conn, proposal_id)) is not None:
            return status
        if reading_id is not None and (
            conn.execute(
                "SELECT 1 FROM reading WHERE id = ? AND item_id = ?", (reading_id, item_id)
            ).fetchone()
            is None
        ):
            raise ValueError("the reading is not this item's")
        _insert_proposal(
            conn,
            proposal_id=proposal_id,
            item_id=item_id,
            reading_id=reading_id,
            chunk=chunk,
            reply=bad.reply,
            status="rejected",
            reason=bad.reason,
            language=None,
        )
        if bad.risk_quotes:
            _flag(conn, item_id, "risk", proposal_id)
    return "rejected"


def record_risk(
    conn: sqlite3.Connection, audit: AuditLog, *, item_id: str, risk_quotes: tuple[str, ...]
) -> bool:
    """Raise the item's derive risk flag for a reply that left no proposal (a `ModelError`
    cut short or not JSON, with `risk_quotes` found in what came back). True if the item now
    has that flag; False if `risk_quotes` is empty or the item is gone, pending or locked.
    The quotes themselves are never stored or logged: their presence is the signal."""
    if not risk_quotes:
        return False
    audit.append(actor=AUDIT_ACTOR, purpose=PURPOSE, op="interpret.risk", item_id=item_id)
    with write_tx(conn):
        ok, _ = _item_text(conn, item_id)
        if not ok:
            return False
        _flag(conn, item_id, "risk", None)
    return True


def record_reading(
    conn: sqlite3.Connection,
    audit: AuditLog,
    *,
    item_id: str,
    kind: str,
    mechanism: str,
    text: str,
    model: str | None,
    provider: str | None,
    confidence: float | None,
    language: str | None,
    pages: int | None,
) -> str | None:
    """Store a reading of the item and set its next step to 'derive' (pre-flight F8), with a
    `change` row naming the mechanism (CON-5.14). None, with nothing written, if the item is
    gone, pending or locked."""
    audit.append(actor=AUDIT_ACTOR, purpose=PURPOSE, op="interpret.reading", item_id=item_id)
    reading_id = str(uuid.uuid7())
    with write_tx(conn):
        ok, _ = _item_text(conn, item_id)
        if not ok:
            return None
        now = _now()
        conn.execute(
            "INSERT INTO reading (id, item_id, kind, mechanism, model, provider, confidence, "
            "language, pages, text, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                reading_id,
                item_id,
                kind,
                mechanism,
                model,
                provider,
                confidence,
                language,
                pages,
                text,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO interpret_state (item_id, status, step, updated_at) "
            "VALUES (?, 'waiting', 'derive', ?) "
            "ON CONFLICT (item_id) DO UPDATE SET step = 'derive', updated_at = excluded.updated_at",
            (item_id, now),
        )
        _change(
            conn,
            actor=AUDIT_ACTOR,
            op="interpret.reading",
            item_id=item_id,
            mechanism="code" if mechanism == "code" else "judgement",
            proposal_id=None,
        )
    return reading_id


def supersede(
    conn: sqlite3.Connection, item_id: str, *, keep_reading_ids: frozenset[str] = frozenset()
) -> None:
    """The item's applied proposals become 'superseded' and their facts go; its readings,
    except `keep_reading_ids`, get `superseded_at`. Flags stay, so a sign of risk never goes
    through reinterpretation (pre-flight F24). The caller holds `write_tx`."""
    if not conn.in_transaction:
        raise RuntimeError("supersede runs inside the caller's write transaction")
    now = _now()
    old = [
        r[0]
        for r in conn.execute(
            "SELECT id FROM proposal WHERE item_id = ? AND status = 'applied'", (item_id,)
        )
    ]
    for pid in old:
        conn.execute("DELETE FROM fact WHERE proposal_id = ?", (pid,))
        conn.execute("UPDATE proposal SET status = 'superseded' WHERE id = ?", (pid,))
        _change(
            conn,
            actor=AUDIT_ACTOR,
            op="interpret.supersede",
            item_id=item_id,
            mechanism="code",
            proposal_id=pid,
        )
    for (rid,) in conn.execute(
        "SELECT id FROM reading WHERE item_id = ? AND superseded_at IS NULL", (item_id,)
    ).fetchall():
        if rid not in keep_reading_ids:
            conn.execute("UPDATE reading SET superseded_at = ? WHERE id = ?", (now, rid))


_FLAG_OP = {"risk": "flag_risk", "instruction_attempt": "flag_instruction_attempt"}


def _raises(body: str, kind: str) -> bool:
    """Whether a stored proposal body holds an operation raising a flag of `kind`."""
    try:
        data = json.loads(body)
    except ValueError:
        return False
    if kind == "risk":
        return bool(risk_in_data(data))
    ops = data.get("operations") if isinstance(data, dict) else None
    return isinstance(ops, list) and any(
        isinstance(o, dict) and o.get("op") == _FLAG_OP[kind] for o in ops
    )


def revert_proposal(
    conn: sqlite3.Connection, audit: AuditLog, proposal_id: str, *, actor: str
) -> bool:
    """Undo one applied proposal as a unit (CON-5.13): its facts go; each derive flag it holds
    goes too, unless another proposal of the item also raised it (an applied one, or for risk
    a rejected one), in which case the flag moves to that proposal (pre-flight F24). Status
    'reverted', a `change` row by code, and the item's state 'done' so it is not redone
    automatically. False if the proposal is not applied or its item is not visible."""
    row = conn.execute("SELECT item_id FROM proposal WHERE id = ?", (proposal_id,)).fetchone()
    item_id = None if row is None else row["item_id"]
    audit.append(actor=actor, purpose="owner", op="interpret.revert", item_id=item_id)
    with write_tx(conn):
        row = conn.execute(
            "SELECT item_id, status FROM proposal WHERE id = ?", (proposal_id,)
        ).fetchone()
        if row is None or row["status"] != "applied" or not _item_text(conn, row["item_id"])[0]:
            return False
        item_id = row["item_id"]
        conn.execute("DELETE FROM fact WHERE proposal_id = ?", (proposal_id,))
        others = conn.execute(
            "SELECT id, status, body FROM proposal WHERE item_id = ? AND id != ? "
            "AND status IN ('applied', 'rejected') ORDER BY created_at DESC, id DESC",
            (item_id, proposal_id),
        ).fetchall()
        flags = conn.execute(
            "SELECT kind FROM item_flag WHERE proposal_id = ? AND source = 'derive'",
            (proposal_id,),
        ).fetchall()
        for (kind,) in flags:
            heir = next(
                (
                    o["id"]
                    for o in others
                    if (o["status"] == "applied" or kind == "risk") and _raises(o["body"], kind)
                ),
                None,
            )
            if heir is None:
                conn.execute(
                    "DELETE FROM item_flag WHERE item_id = ? AND kind = ? AND source = 'derive'",
                    (item_id, kind),
                )
            else:
                conn.execute(
                    "UPDATE item_flag SET proposal_id = ? "
                    "WHERE item_id = ? AND kind = ? AND source = 'derive'",
                    (heir, item_id, kind),
                )
        conn.execute(
            "UPDATE proposal SET status = 'reverted', reason = ? WHERE id = ?",
            (REVERTED, proposal_id),
        )
        _change(
            conn,
            actor=actor,
            op="interpret.revert",
            item_id=item_id,
            mechanism="code",
            proposal_id=proposal_id,
        )
        now = _now()
        conn.execute(
            "INSERT INTO interpret_state (item_id, status, reason, updated_at) "
            "VALUES (?, 'done', ?, ?) ON CONFLICT (item_id) DO UPDATE SET status = 'done', "
            "reason = excluded.reason, next_try_at = NULL, updated_at = excluded.updated_at",
            (item_id, UNDONE, now),
        )
    return True
