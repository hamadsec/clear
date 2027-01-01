"""Proposals checked by code and applied in one write transaction (CON-5.11 to CON-5.14).

A model proposes; this module decides. `check` holds the rules: every quote must be found in
the text the model was given, exactly (after Unicode NFC, white-space folding and, from 0.3.2,
typographic punctuation in its plain form), and every value must pass its type's rule. A fact
whose value breaks its own rule, or whose own field broke its schema rule (0.3.2), is left out
alone and counted in the proposal's reason (0.3.1), and if no fact is left the proposal is
rejected (0.3.2). Every rule that guards against
injected text (a quote not found, the same fact twice, too many operations; and, before this,
anything outside the vocabulary) still rejects the whole proposal. Nothing is repaired.
`apply_proposal` then writes facts, flags, proposed actions and change rows in one `write_tx`,
for one visible, unlocked item only.

A `propose_action` (derive/2, Phase 5) is checked as a fact is: its quote found exactly, or the
whole proposal rejected; a date that is no real day, or more than 5 years from the capture time,
an `ends_on` without or before its `due_on`, or a blank option leaves that action out alone.
A date is then kept only when a current date fact of the item (this proposal's included) holds
that day, or the action's own quote gives it (plan addition 2); otherwise it is stored as NULL
and the action kept undated. No action is stored for an item with a risk flag (FR-16.8).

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
from clear.help.route import flag_word_list, word_list_flagged
from clear.interpret.openrouter import Reply
from clear.interpret.points import BadProposal, risk_in_data
from clear.interpret.prompts import DERIVE_TAG, fence_escapes
from clear.interpret.schemas import (
    MAX_ACTIONS_PER_PROPOSAL,
    VOCABULARY,
    AddFact,
    DeriveProposal,
    FlagInstructionAttempt,
    FlagRisk,
    ProposeAction,
)
from clear.items import _VISIBLE  # the one rule for which items readers may see

AUDIT_ACTOR = "worker"
PURPOSE = "interpret"
MAX_OPERATIONS = 200
VALUE_MAX = 300
NOT_FOUND = "quote not found in the content"
REVERTED = "reverted by the owner"
UNDONE = "interpretation undone by the owner"

# "stale": the item's state changed since the worker's pass last read it (the owner asked for
# it again, or undid it): nothing of the proposal is written but a sign of risk.
Outcome = Literal["applied", "rejected", "superseded", "reverted", "item_gone", "stale"]
Op = AddFact | FlagInstructionAttempt | FlagRisk | ProposeAction
DATE_SPAN_YEARS = 5  # an action's trigger_on, due_on and ends_on: at most this far from capture


@dataclass(frozen=True)
class Located:
    op: Op  # an add_fact carries the values that will be stored (code's parse beats the model)
    start: int  # absolute in the item's text (original or reading)
    end: int
    words: str = ""  # the source's own words at the span, as found


@dataclass(frozen=True)
class Undone:
    """What one revert removed: the facts of every proposal it undid."""

    facts_removed: int


class Rejected(Exception):
    """A proposal that breaks a rule. `reason` is a fixed sentence, never content."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _BadValue(Rejected):
    """A fact's value breaks its own type's rule: that fact is left out, not the proposal."""


@dataclass(frozen=True)
class Checked:
    """What `check` keeps, and a fixed sentence for each fact it left out (never content)."""

    located: list[Located]
    dropped: tuple[str, ...] = ()
    actions_dropped: int = 0  # how many of `dropped` are actions (the rest are facts)

    @property
    def reason(self) -> str | None:
        """What was left out, in plain words, for the proposal's reason; None if nothing was."""
        if not self.dropped:
            return None
        n, a = len(self.dropped), self.actions_dropped
        f = n - a
        facts = f"{f} fact{'s' if f != 1 else ''}"
        actions = f"{a} action{'s' if a != 1 else ''}"
        what = facts if not a else actions if not f else f"{facts} and {actions}"
        if n == 1:
            return f"{what} was left out because it broke a rule ({self.dropped[0]})"
        return f"{what} were left out because they broke a rule (the first: {self.dropped[0]})"

    @property
    def nothing_left(self) -> bool:
        """Facts or actions were left out and none survived: the model tried and failed, which
        is not the same as an honest empty list (0.3.2, review I-2)."""
        kept = (AddFact, ProposeAction)
        return bool(self.dropped) and not any(isinstance(loc.op, kept) for loc in self.located)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# --- finding a quote -------------------------------------------------------------------------

# A run of combining marks longer than this is cut into pieces. Normal text never has one; a
# hostile one is bounded, and at worst a quote across it is not found (a rejection).
_SEGMENT_MAX = 32


Folded = tuple[str, list[int], list[int]]

# Typographic punctuation and its plain form are the same character to `locate` (0.3.2): curly
# quotes and apostrophes, guillemets, dashes, the minus sign and the ellipsis. Each is mapped
# on both sides, and the span found is the original's own characters. Nothing else is folded:
# no case, no compatibility forms, no markup, no dropped or joined words.
_PLAIN = str.maketrans(
    {
        **dict.fromkeys("\u2018\u2019\u201a\u201b\u2039\u203a", "'"),
        **dict.fromkeys("\u201c\u201d\u201e\u201f\u00ab\u00bb", '"'),
        **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
        "\u2026": "...",
    }
)


def _folded(text: str) -> Folded:
    """`text` in NFC with typographic punctuation in its plain form and every run of white
    space as one space, and for each character of that the [start, end) in `text` it came
    from (an ellipsis's three dots all come from the ellipsis).

    NFC is taken piece by piece: a piece is a starter with the marks after it, and a new piece
    begins only where normalising the two together changes nothing. A starter blocks any
    composition across it, so the pieces' NFC is the whole text's NFC."""
    chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []

    def emit(piece: str, at: int, to: int) -> None:
        for ch in unicodedata.normalize("NFC", piece).translate(_PLAIN):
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
    """NFC, typographic punctuation in its plain form, white space folded to single spaces,
    and trimmed."""
    return " ".join(unicodedata.normalize("NFC", text).translate(_PLAIN).split())


def locate(source: str, quote: str, occurrence: int) -> tuple[int, int]:
    """[start, end) in `source` of the `occurrence`-th (from 1, not overlapping) exact match of
    `quote`, both compared in NFC with white space folded and typographic punctuation in its
    plain form (0.3.2); case is kept. The span found must
    fold to exactly the quote, so a match that begins or ends inside a composed letter fails.
    A quote found exactly once is that span whatever its occurrence number (0.3.3); a quote
    found more often needs an occurrence it reaches. Raises Rejected: no fuzzy match, no repair
    (Review Focus 5).

    A quote of the text as the model saw it, with the frame's own tag escaped by `fence`, is
    found too, and maps to the tag in `source` (Task 10 review I1). No other escape is undone."""
    return _Finder(source).find(quote, occurrence)


class _Finder:
    """`locate` over one source, its foldings made once (up to 200 quotes are looked for)."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.folding = _folded(source)
        self._framed: tuple[str, Folded, list[int], list[int], set[int]] | None = None

    def find(self, quote: str, occurrence: int) -> tuple[int, int]:
        try:
            return _locate(self.source, self.folding, quote, occurrence)
        except Rejected:
            if "&lt;" not in quote:
                raise
        framed, folding, starts, ends, inside = self._view()
        if framed == self.source:
            raise Rejected(NOT_FOUND)
        start, end = _locate(framed, folding, quote, occurrence)
        if start in inside or end in inside:  # part of an escaped tag is not the tag
            raise Rejected(NOT_FOUND)
        return starts[start], ends[end - 1]

    def _view(self) -> tuple[str, Folded, list[int], list[int], set[int]]:
        """The source as `fence` shows it to the model; for each of its characters the
        [start, end) in the source it stands for (an escaped tag stands for the whole tag); and
        the positions inside an escaped tag, where a match may neither begin nor end."""
        if self._framed is None:
            chars: list[str] = []
            starts: list[int] = []
            ends: list[int] = []
            inside: set[int] = set()
            at = 0
            for start, end, escaped in fence_escapes(self.source, DERIVE_TAG):
                for i in range(at, start):
                    chars.append(self.source[i])
                    starts.append(i)
                    ends.append(i + 1)
                inside.update(range(len(chars) + 1, len(chars) + len(escaped)))
                chars += escaped
                starts += [start] * len(escaped)
                ends += [end] * len(escaped)
                at = end
            for i in range(at, len(self.source)):
                chars.append(self.source[i])
                starts.append(i)
                ends.append(i + 1)
            framed = "".join(chars)
            self._framed = (framed, _folded(framed), starts, ends, inside)
        return self._framed


def _locate(source: str, folding: Folded, quote: str, occurrence: int) -> tuple[int, int]:
    q = _norm(quote)
    if not q or occurrence < 1:
        raise Rejected(NOT_FOUND)
    folded, starts, ends = folding
    pos, at = -1, 0
    for n in range(occurrence):
        found = folded.find(q, at)
        if found < 0:
            # Found exactly once: that is the one span, whatever number the model gave (0.3.3).
            if n == 1:
                break
            raise Rejected(NOT_FOUND)
        pos, at = found, found + len(q)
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

# Digits are ASCII [0-9] in every pattern: `\d` would take any script's digits and store them.
# Other scripts' digits are first turned into ASCII by `_ascii_digits`.
_D_M_Y = re.compile(r"([0-9]{1,2})\.([0-9]{1,2})\.([0-9]{4})")
_D_M = re.compile(r"([0-9]{1,2})\.([0-9]{1,2})\.")
_ISO = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")
_D_MONTH_Y = re.compile(r"([0-9]{1,2})\.? ([^\W\d_]+) ([0-9]{4})")

_MIN_DAY, _MAX_DAY = date(1900, 1, 1), date(2100, 12, 31)


def _ascii_digits(text: str) -> str | None:
    """`text` with every Unicode decimal digit (Urdu, Arabic-Indic, full-width, ...) written as
    its ASCII digit; None if it mixes digits of more than one script, which is no number."""
    zeros: set[int] = set()
    out: list[str] = []
    for ch in text:
        d = unicodedata.decimal(ch, None)
        if d is None:
            out.append(ch)
        else:
            zeros.add(ord(ch) - d)
            out.append(str(d))
    return None if len(zeros) > 1 else "".join(out)


def _day(y: int, m: int, d: int) -> str | None:
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return None


def _iso_or_none(value: str | None) -> str | None:
    """A model's `iso_date` as a real calendar date in range, in ASCII, or None."""
    m = _ISO.fullmatch(_ascii_digits(value or "") or "")
    if m is None:
        return None
    got = _day(int(m[1]), int(m[2]), int(m[3]))
    return got if got is not None and _MIN_DAY.isoformat() <= got <= _MAX_DAY.isoformat() else None


def _parse_date(quote: str, model_iso: str | None) -> tuple[bool, str | None]:
    """(whether the quote is wholly one of the known forms, its date or None if that is no
    real day). The quote's digits are read in any one script. A day and month alone
    ('3.1.') take the year of the model's own valid `iso_date`, the one part code cannot
    know without the capture time; without one, the quote is left to the model's
    `iso_date` rule."""
    quote = _ascii_digits(quote) or ""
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
_FI_NUMBER = r"([0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(?:,([0-9]{1,4}))?"  # 1 234,50
_EN_NUMBER = r"([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]{1,4}))?"  # 1,234.50
_CURRENCY = r"(€|[A-Z]{3})"
_AMOUNT_FORMS = (
    re.compile(_SIGN + _FI_NUMBER + r" ?" + _CURRENCY),  # 1 234,50 €
    re.compile(_SIGN + r"€ ?" + _EN_NUMBER),  # €1,234.50
    re.compile(_SIGN + _EN_NUMBER + r" ?" + _CURRENCY),  # 1234.50 EUR
)


def _parse_amount(quote: str) -> tuple[str, str] | None:
    """(amount, currency) by code, or None. A quote two forms read differently ('1,234 EUR':
    1.234 in Finnish, 1234 in English) is not parsed: code does not guess. The quote's
    digits are read in any one script and the amount is given in ASCII."""
    quote = _ascii_digits(quote) or ""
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

# Why an add_fact was left out for one of its own fields (0.3.2): fixed sentences chosen by the
# field's name alone, never Pydantic's message, which carries the reply (pre-flight F4).
_OWN_FIELD_RULES = {
    "value": f"a fact's value is missing or longer than {VALUE_MAX} characters",
    "occurrence": "a fact's occurrence is not a whole number from 1 to 50",
    "iso_date": "a fact's iso_date is not text",
    "amount": "a fact's amount is not text",
    "currency": "a fact's currency is not text",
    "confidence": "a fact's confidence is missing or not a number from 0 to 1",
    "language": "a fact's language is missing or not an ISO 639 code",
}

_OWN_FIELD_RULES_ACTION = {
    "action": "an action's action is not text or is longer than 200 characters",
    "trigger": "an action's trigger is not text or is longer than 200 characters",
    "trigger_on": "an action's trigger_on is not text",
    "due_on": "an action's due_on is not text",
    "ends_on": "an action's ends_on is not text",
    "consequence": "an action's consequence is not text or is longer than 300 characters",
    "other_party": "an action's other_party is not text or is longer than 120 characters",
    "options": "an action's options are not 2 to 5 short texts",
    "confidence": "an action's confidence is missing or not a number from 0 to 1",
    "language": "an action's language is missing or not an ISO 639 code",
}

_AMOUNT = re.compile(r"-?[0-9]{1,12}(\.[0-9]{1,4})?")
_CURRENCY_CODE = re.compile(r"[A-Z]{3}")


def _plain_norm(text: str) -> str:
    """NFC and white space folded, without the typographic folding: that is for locating a
    quote only, so a dash before a number is never read as a minus sign (0.3.4, review M2)."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def _fact(op: AddFact, words: str) -> AddFact:
    """The fact as it will be stored: code's parse in place of the model's where it has one,
    and then the quote's own words as the value. Raises _BadValue on a rule broken."""
    quote = _plain_norm(words)
    update: dict[str, str | None] = {}
    if op.type in ("person", "place"):
        value = _plain_norm(op.value)
        if not value or value.casefold() not in quote.casefold():
            raise _BadValue(f"a {op.type}'s value is not in its quote")
    elif op.type == "date":
        matched, parsed = _parse_date(quote, op.iso_date)
        iso = _iso_or_none(parsed if matched else op.iso_date)
        if iso is None:
            raise _BadValue("a date needs a real calendar date between 1900 and 2100")
        update = {"iso_date": iso, "value": words} if matched else {"iso_date": iso}
    elif op.type == "amount":
        code = _parse_amount(quote)
        if code is not None:
            update = {"amount": code[0], "currency": code[1], "value": words}
        amount, currency = code or (_ascii_digits(op.amount or ""), op.currency)
        if not amount or _AMOUNT.fullmatch(amount) is None:
            raise _BadValue("an amount must be a decimal number")
        if currency is not None and _CURRENCY_CODE.fullmatch(currency) is None:
            raise _BadValue("a currency must be three capital letters")
        update.setdefault("amount", amount)  # stored in ASCII digits
    value = update.get("value") or op.value
    if update == {k: getattr(op, k) for k in update}:
        update = {}
    if not value.strip():
        raise _BadValue("a fact's value is empty")
    if len(value) > VALUE_MAX:
        raise _BadValue(f"a fact's value is longer than {VALUE_MAX} characters")
    return op.model_copy(update=update) if update else op


def _years_from(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29 February, in a year without one
        return day.replace(year=day.year + years, day=28)


def _captured_day(captured_at: str | None) -> date | None:
    try:
        return date.fromisoformat((captured_at or "")[:10])
    except ValueError:
        return None


_DATE_FIELDS = ("trigger_on", "due_on", "ends_on")


def _action(op: ProposeAction, captured: date | None) -> ProposeAction:
    """The action's own rules (Phase 5): each date a real day within DATE_SPAN_YEARS of the
    capture day, stored in ASCII; ends_on only with a due_on, and not before it; no blank option.
    Raises _BadValue on a rule broken. Whether a date is backed is decided at write time."""
    update: dict[str, str] = {}
    for name in _DATE_FIELDS:
        raw = getattr(op, name)
        if raw is None:
            continue
        iso = _iso_or_none(raw)
        if iso is None:
            raise _BadValue(f"an action's {name} is not a real day")
        if captured is not None and not (
            _years_from(captured, -DATE_SPAN_YEARS)
            <= date.fromisoformat(iso)
            <= _years_from(captured, DATE_SPAN_YEARS)
        ):
            raise _BadValue(
                f"an action's {name} is more than {DATE_SPAN_YEARS} years from the capture time"
            )
        if iso != raw:
            update[name] = iso
    due, ends = update.get("due_on", op.due_on), update.get("ends_on", op.ends_on)
    if ends is not None and due is None:
        raise _BadValue("an action's ends_on needs a due_on")
    if ends is not None and due is not None and ends < due:
        raise _BadValue("an action's ends_on is before its due_on")
    if op.options is not None and any(not o.strip() for o in op.options):
        raise _BadValue(_OWN_FIELD_RULES_ACTION["options"])
    return op.model_copy(update=update) if update else op


# A date of a known form inside a longer quote ('eräpäivä 15.1.2027'), not inside a longer
# number. `_parse_date` then reads each one whole, as it reads a date fact's quote.
_DATES_IN = (
    re.compile(r"(?<![0-9.])[0-9]{1,2}\.[0-9]{1,2}\.[0-9]{4}(?![0-9])"),
    re.compile(r"(?<![0-9-])[0-9]{4}-[0-9]{2}-[0-9]{2}(?![0-9-])"),
    re.compile(r"(?<![0-9])[0-9]{1,2}\.? [^\W\d_]+ [0-9]{4}(?![0-9])"),
    re.compile(r"(?<![0-9.])[0-9]{1,2}\.[0-9]{1,2}\.(?![0-9])"),
)


def _days_in(words: str, op: ProposeAction, captured: date | None) -> set[str]:
    """Every day the quote's own words give. A day and month alone ('15.1.') take the year of
    one of the action's own dates, only if that year is the capture year or the next."""
    text = _ascii_digits(words) or ""
    years = {captured.year, captured.year + 1} if captured is not None else set()
    hints = [d for d in (getattr(op, f) for f in _DATE_FIELDS) if d and int(d[:4]) in years]
    days: set[str] = set()
    for form in _DATES_IN:
        for m in form.finditer(text):
            for hint in (None, *hints):
                matched, day = _parse_date(m.group(), hint)
                if matched and day is not None:
                    days.add(day)
    return days


def _backed(
    op: ProposeAction, words: str, fact_days: set[str], captured: date | None
) -> ProposeAction:
    """The action with each date kept only when a current date fact holds that day or its own
    quote gives it (plan addition 2); otherwise NULL, the action kept undated. An ends_on left
    without its due_on goes too."""
    known = fact_days | _days_in(words, op, captured)
    update: dict[str, str | None] = {
        name: None
        for name in _DATE_FIELDS
        if getattr(op, name) is not None and getattr(op, name) not in known
    }
    if update.get("due_on", op.due_on) is None and op.ends_on is not None:
        update["ends_on"] = None
    return op.model_copy(update=update) if update else op


def check(
    p: DeriveProposal, *, source: str, offset: int, captured_at: str | None = None
) -> Checked:
    """Every operation located and checked (CON-5.11). A fact whose value breaks its type's
    rule, an action whose own field breaks its rule, or either left out by the parse for one of
    its own fields (`p.unfit`), is left out and named in `dropped`, numbered by its place in
    the reply; any other broken rule, including a left-out operation's quote not found, raises
    Rejected for the whole proposal. `source` is the text exactly as the model was given it;
    `offset` is where it begins in the item's text, so the spans returned are absolute.
    `captured_at`: the item's capture time, for the span of an action's dates (None: not
    checked). The shape is Pydantic's."""
    unfit = {u.position: u for u in p.unfit}
    total = len(p.operations) + len(unfit)
    if total > MAX_OPERATIONS:
        raise Rejected(f"more than {MAX_OPERATIONS} operations")
    proposed = sum(isinstance(op, ProposeAction) for op in p.operations)
    proposed += sum(u.op == "propose_action" for u in unfit.values())
    if proposed > MAX_ACTIONS_PER_PROPOSAL:
        raise Rejected(f"more than {MAX_ACTIONS_PER_PROPOSAL} actions")
    captured = _captured_day(captured_at)
    finder = _Finder(source)  # once: up to 200 quotes are looked for in it
    out: list[Located] = []
    dropped: list[str] = []
    actions_dropped = 0
    seen: set[tuple[str, str | None, int, int]] = set()
    kept = iter(p.operations)
    for n in range(1, total + 1):
        if (u := unfit.get(n - 1)) is not None:
            # Left out for its own field, but its quote must still be in the content (0.3.2).
            try:
                finder.find(u.quote, u.occurrence)
            except Rejected as e:
                raise Rejected(f"operation {n}: {e.reason}") from None
            is_action = u.op == "propose_action"
            rules = _OWN_FIELD_RULES_ACTION if is_action else _OWN_FIELD_RULES
            dropped.append(f"operation {n}: {rules[u.field]}")
            actions_dropped += is_action
            continue
        op = next(kept)
        try:
            occurrence = op.occurrence if isinstance(op, (AddFact, ProposeAction)) else 1
            start, end = finder.find(op.quote, occurrence)
            if isinstance(op, AddFact):
                try:
                    op = _fact(op, source[start:end])
                except _BadValue as e:
                    dropped.append(f"operation {n}: {e.reason}")
                    continue
                key: tuple[str, str | None, int, int] = (op.type, op.value, start, end)
                if key in seen:
                    raise Rejected("the same fact is proposed twice")
                seen.add(key)
            elif isinstance(op, ProposeAction):
                try:
                    op = _action(op, captured)
                except _BadValue as e:
                    dropped.append(f"operation {n}: {e.reason}")
                    actions_dropped += 1
                    continue
                key = ("propose_action", op.action, start, end)
                if key in seen:
                    raise Rejected("the same action is proposed twice")
                seen.add(key)
        except Rejected as e:
            raise Rejected(f"operation {n}: {e.reason}") from None
        out.append(Located(op, offset + start, offset + end, source[start:end]))
    return Checked(out, tuple(dropped), actions_dropped)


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


def _stale(conn: sqlite3.Connection, item_id: str, state_version: int | None) -> bool:
    """Whether the item's state is no longer at `state_version`, the version the worker's pass
    last read or wrote (Task 9 review I1). None: not checked (a caller outside a pass)."""
    if state_version is None:
        return False
    row = conn.execute(
        "SELECT version FROM interpret_state WHERE item_id = ?", (item_id,)
    ).fetchone()
    return row is None or int(row["version"]) != state_version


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
    """One proposal row. Its vocabulary is the one the point was asked in (VOCABULARY), not the
    one the reply names: a pass, and the items whose next actions are still to be proposed, are
    judged by what was asked (a derive/1 answer to a derive/2 request simply proposes none)."""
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
    state_version: int | None = None,
) -> Outcome:
    """Check `p` against `source` (the chunk as sent, at `offset` in the item's text or in
    reading `reading_id`) and write it, whole or not at all, in one `write_tx`.

    - The item gone, pending in an import, or locked: "item_gone", nothing written.
    - `proposal_id` already stored: its status, unchanged (CON-5.12).
    - Rejected by a rule: a `rejected` proposal with its reason and no fact; a `flag_risk` in
      it still raises the item's risk flag (FR-16.8).
    - A fact whose value breaks its own rule is left out alone; the proposal is applied with
      the rest, and its reason says how many facts were left out (0.3.1). If facts were left
      out and none is left, the proposal is rejected with that reason instead, so it does not
      replace the earlier interpretation; an honest empty list is still applied (0.3.2).
    - Otherwise "applied": if `supersede_before`, the item's earlier interpretation is first
      superseded (pre-flight F8), keeping `keep_reading_ids` and this proposal's reading; then
      each fact with a `change` row (judgement, this proposal), each flag, and then each
      proposed action with its dates kept only where backed (none if the item now has a risk
      flag, FR-16.8).
    - The item's state no longer at `state_version` (the owner reinterpreted or reverted while
      the call was out): "stale", and nothing is written but a `flag_risk`'s risk flag.

    The audit line is appended first, as an attempt, outside the holdings transaction."""
    audit.append(actor=AUDIT_ACTOR, purpose=PURPOSE, op="interpret.apply", item_id=item_id)
    row = conn.execute("SELECT captured_at FROM item WHERE id = ?", (item_id,)).fetchone()
    captured_at = None if row is None else str(row["captured_at"])
    try:
        checked = check(p, source=source, offset=offset, captured_at=captured_at)
        located, reason, dropped = checked.located, None, checked.reason
        if checked.nothing_left:  # rejected: the earlier interpretation stays (0.3.2)
            located, reason, dropped = [], checked.reason, None
    except Rejected as e:
        located, reason, dropped = [], e.reason, None
    with write_tx(conn):
        ok, text = _item_text(conn, item_id)
        if not ok:
            return "item_gone"
        if (status := _stored(conn, proposal_id)) is not None:
            return status
        if _stale(conn, item_id, state_version):
            if any(isinstance(op, FlagRisk) for op in p.operations):
                _flag(conn, item_id, "risk", None)  # a sign of risk is never lost (FR-16.8)
            return "stale"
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
            # An attack that gets its reply rejected is still flagged (Task 10 review I1).
            if any(isinstance(op, FlagInstructionAttempt) for op in p.operations):
                _flag(conn, item_id, "instruction_attempt", proposal_id)
            return "rejected"
        if supersede_before:
            keep = keep_reading_ids | ({reading_id} if reading_id else set())
            supersede(conn, item_id, by=proposal_id, keep_reading_ids=frozenset(keep))
        _insert_proposal(
            conn,
            proposal_id=proposal_id,
            item_id=item_id,
            reading_id=reading_id,
            chunk=chunk,
            reply=reply,
            status="applied",
            reason=dropped,  # what was left out for a bad value, in plain words, or None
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
            if isinstance(op, ProposeAction):
                continue  # after every fact: a date is backed by this proposal's facts too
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
        _insert_actions(
            conn,
            item_id=item_id,
            proposal_id=proposal_id,
            reading_id=reading_id,
            located=located,
            model=reply.model,
            captured_at=captured_at,
            now=now,
        )
    return "applied"


def _risk_flagged(conn: sqlite3.Connection, item_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM item_flag WHERE item_id = ? AND kind = 'risk' LIMIT 1", (item_id,)
    ).fetchone()
    return row is not None


def _insert_actions(
    conn: sqlite3.Connection,
    *,
    item_id: str,
    proposal_id: str,
    reading_id: str | None,
    located: list[Located],
    model: str,
    captured_at: str | None,
    now: str,
) -> None:
    """The proposal's actions, inside apply's transaction, after its facts and flags. None for
    an item with a risk flag (FR-16.8), whatever raised it. Each date is kept only when a
    current date fact of the item (this proposal's now among them) or the action's own quote
    holds that day (plan addition 2). No change row: an action proposed changes nothing the
    owner sees until the gate (Task 3) decides on it."""
    actions = [loc for loc in located if isinstance(loc.op, ProposeAction)]
    if not actions or _risk_flagged(conn, item_id):
        return
    fact_days = {
        str(f["iso_date"])
        for f in current_facts(conn, item_id)
        if f["type"] == "date" and f["iso_date"]
    }
    captured = _captured_day(captured_at)
    for loc in actions:
        op = _backed(cast(ProposeAction, loc.op), loc.words, fact_days, captured)
        conn.execute(
            "INSERT INTO proposed_action (id, item_id, proposal_id, reading_id, span_start, "
            "span_end, action, trigger, trigger_on, due_on, ends_on, consequence, owed_by, "
            "other_party, set_by_other, gated, options, confidence, language, model, derived_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(uuid.uuid7()),
                item_id,
                proposal_id,
                reading_id,
                loc.start,
                loc.end,
                op.action,
                op.trigger,
                op.trigger_on,
                op.due_on,
                op.ends_on,
                op.consequence,
                op.owed_by,
                op.other_party,
                int(op.set_by_other),
                int(op.gated),
                None if op.options is None else json.dumps(op.options, ensure_ascii=False),
                op.confidence,
                op.language,
                model,
                now,
            ),
        )


def record_bad_proposal(
    conn: sqlite3.Connection,
    audit: AuditLog,
    *,
    proposal_id: str,
    item_id: str,
    reading_id: str | None,
    chunk: int,
    bad: BadProposal,
    state_version: int | None = None,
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
        if _stale(conn, item_id, state_version):
            if bad.risk_quotes:
                _flag(conn, item_id, "risk", None)  # a sign of risk is never lost (FR-16.8)
            return "stale"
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
        if _raises_op(bad.reply.data, "instruction_attempt"):
            _flag(conn, item_id, "instruction_attempt", proposal_id)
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


def record_word_list(conn: sqlite3.Connection, audit: AuditLog, *, item_id: str) -> bool:
    """Raise the item's word-list risk flag: a source text of it (its own text, a transcript,
    a photo's or a file's text) matched the word list (final review I1). True if the item now
    has that flag; False if it is gone, pending or locked. Nothing is written, and no audit line,
    when it already has it."""
    if word_list_flagged(conn, item_id):
        return True
    audit.append(actor=AUDIT_ACTOR, purpose=PURPOSE, op="interpret.risk", item_id=item_id)
    with write_tx(conn):
        ok, _ = _item_text(conn, item_id)
        if not ok:
            return False
        flag_word_list(conn, item_id)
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
    state_version: int | None = None,
) -> str | None:
    """Store a reading of the item and set its next step to 'derive' (pre-flight F8), with a
    `change` row naming the mechanism (CON-5.14); the state's version goes up by one. None,
    with nothing written, if the item is gone, pending or locked, or its state is no longer at
    `state_version` (Task 9 review I1)."""
    audit.append(actor=AUDIT_ACTOR, purpose=PURPOSE, op="interpret.reading", item_id=item_id)
    reading_id = str(uuid.uuid7())
    with write_tx(conn):
        ok, _ = _item_text(conn, item_id)
        if not ok or _stale(conn, item_id, state_version):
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
            "ON CONFLICT (item_id) DO UPDATE SET step = 'derive', version = version + 1, "
            "updated_at = excluded.updated_at",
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


def current_facts(conn: sqlite3.Connection, item_id: str) -> list[sqlite3.Row]:
    """The item's facts as every read path shows them: those of its applied proposals only.
    A superseded proposal keeps its facts so a revert can bring them back (CON-5.13); they
    are hidden here as `_VISIBLE` hides pending items. An item whose import is pending or being
    reverted shows none (Task 6 re-review N3). No other module reads `fact`."""
    return conn.execute(
        "SELECT f.* FROM fact f JOIN proposal p ON p.id = f.proposal_id "  # noqa: S608
        f"JOIN item i ON i.id = f.item_id WHERE f.item_id = ? AND p.status = 'applied' "
        f"AND {_VISIBLE} ORDER BY f.span_start, f.id",
        (item_id,),
    ).fetchall()


def current_action_proposals(conn: sqlite3.Connection, item_id: str) -> list[sqlite3.Row]:
    """The item's proposed actions as the gate reads them: those of its applied proposals only,
    in the order of their spans. Superseded ones are kept for a revert and hidden here; none
    for an item whose import is pending or being reverted. No other module reads
    `proposed_action`."""
    return conn.execute(
        "SELECT a.* FROM proposed_action a JOIN proposal p ON p.id = a.proposal_id "  # noqa: S608
        "JOIN item i ON i.id = a.item_id WHERE a.item_id = ? AND p.status = 'applied' "
        f"AND {_VISIBLE} ORDER BY a.span_start, a.id",
        (item_id,),
    ).fetchall()


def proposed_actions_by_id(conn: sqlite3.Connection, ids: list[str]) -> dict[str, sqlite3.Row]:
    """Proposed actions by id, with the words they quote (`quote`), whatever their proposal's
    state (superseded ones and their readings included; reverted ones are gone). Only for the
    gate, to know a re-derivation's action as the same obligation in other words (Phase 5
    review I2, I4); every other read uses `current_action_proposals`."""
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        "SELECT a.*, substr(CASE WHEN a.reading_id IS NULL THEN o.text ELSE r.text END, "  # noqa: S608
        "a.span_start + 1, a.span_end - a.span_start) AS quote FROM proposed_action a "
        "LEFT JOIN reading r ON r.id = a.reading_id "
        f"LEFT JOIN original o ON o.item_id = a.item_id WHERE a.id IN ({marks})",
        ids,
    ).fetchall()
    return {str(r["id"]): r for r in rows}


def items_with_commitment_or_date(conn: sqlite3.Connection) -> set[str]:
    """The visible items with a current commitment or date fact: those whose next actions
    could be proposed (Phase 5, D1). Read only."""
    rows = conn.execute(
        "SELECT DISTINCT f.item_id FROM fact f JOIN proposal p ON p.id = f.proposal_id "  # noqa: S608
        "JOIN item i ON i.id = f.item_id WHERE p.status = 'applied' "
        f"AND f.type IN ('commitment', 'date') AND {_VISIBLE}"
    ).fetchall()
    return {str(r[0]) for r in rows}


def current_readings(conn: sqlite3.Connection, item_id: str) -> list[sqlite3.Row]:
    """The item's readings not superseded, oldest first; none for an item whose import is
    pending or being reverted. No other module reads `reading`."""
    return conn.execute(
        "SELECT r.* FROM reading r JOIN item i ON i.id = r.item_id "  # noqa: S608
        f"WHERE r.item_id = ? AND r.superseded_at IS NULL AND {_VISIBLE} "
        "ORDER BY r.created_at, r.id",
        (item_id,),
    ).fetchall()


def supersede(
    conn: sqlite3.Connection,
    item_id: str,
    *,
    by: str,
    keep_reading_ids: frozenset[str] = frozenset(),
) -> None:
    """The item's applied proposals become 'superseded' by proposal `by`, keeping their facts
    (hidden from `current_facts`); its readings, except `keep_reading_ids`, get
    `superseded_at` and `superseded_by`. One `change` row names `by`, the proposal that
    caused it. Reverting `by` restores all of it. Flags stay, so a sign of risk never goes
    through reinterpretation (pre-flight F24). The caller holds `write_tx`."""
    if not conn.in_transaction:
        raise RuntimeError("supersede runs inside the caller's write transaction")
    now = _now()
    replaced = conn.execute(
        "UPDATE proposal SET status = 'superseded', superseded_by = ? "
        "WHERE item_id = ? AND status = 'applied'",
        (by, item_id),
    ).rowcount
    readings = [
        r[0]
        for r in conn.execute(
            "SELECT id FROM reading WHERE item_id = ? AND superseded_at IS NULL", (item_id,)
        ).fetchall()
        if r[0] not in keep_reading_ids
    ]
    for rid in readings:
        conn.execute(
            "UPDATE reading SET superseded_at = ?, superseded_by = ? WHERE id = ?", (now, by, rid)
        )
    if replaced or readings:
        _change(
            conn,
            actor=AUDIT_ACTOR,
            op="interpret.supersede",
            item_id=item_id,
            mechanism="code",
            proposal_id=by,
        )


_FLAG_OP = {"risk": "flag_risk", "instruction_attempt": "flag_instruction_attempt"}


def _raises(body: str, kind: str) -> bool:
    """Whether a stored proposal body holds an operation raising a flag of `kind`."""
    try:
        data = json.loads(body)
    except ValueError:
        return False
    return _raises_op(data, kind)


def _raises_op(data: object, kind: str) -> bool:
    """Whether a reply's operations, valid or not, hold one raising a flag of `kind`."""
    if kind == "risk":
        return bool(risk_in_data(data))
    ops = data.get("operations") if isinstance(data, dict) else None
    return isinstance(ops, list) and any(
        isinstance(o, dict) and o.get("op") == _FLAG_OP[kind] for o in ops
    )


def _unit(conn: sqlite3.Connection, proposal_id: str, item_id: str) -> tuple[list[str], bool]:
    """What one revert undoes, and whether it restores something.

    A proposal that superseded others began a pass (pre-flight F8: the first applied chunk
    supersedes). The pass's later applied chunks exist only with it, so reverting it reverts
    them too, and the interpretation before the pass comes back whole. They are exactly the
    item's applied proposals after it: a later pass would have superseded it. Any other
    proposal is undone alone."""
    restores = (
        conn.execute(
            "SELECT 1 FROM proposal WHERE superseded_by = ? "
            "UNION ALL SELECT 1 FROM reading WHERE superseded_by = ? LIMIT 1",
            (proposal_id, proposal_id),
        ).fetchone()
        is not None
    )
    if not restores:
        return [proposal_id], False
    later = conn.execute(
        "SELECT id FROM proposal WHERE item_id = ? AND status = 'applied' AND id != ? "
        "AND (created_at, id) > (SELECT created_at, id FROM proposal WHERE id = ?) "
        "ORDER BY created_at, id",
        (item_id, proposal_id, proposal_id),
    ).fetchall()
    return [proposal_id, *(r[0] for r in later)], True


def revert_proposal(
    conn: sqlite3.Connection, audit: AuditLog, proposal_id: str, *, actor: str
) -> Undone | None:
    """Undo one applied proposal as a unit (CON-5.13), returning the item to what came before.

    - Its facts and proposed actions go and it becomes 'reverted' ("reverted by the owner"),
      with a `change` row by code naming it.
    - If it superseded an earlier interpretation, the rest of its pass goes with it (see
      `_unit`), and what it superseded is restored: those proposals are 'applied' again and
      their readings current, with an `interpret.restore` change row. Readings only the
      reverted pass used are let go. The item's state is then 'done' with no reason, as after
      the restored interpretation.
    - Otherwise the item's state is 'done', "interpretation undone by the owner", so it is
      not redone automatically.
    - An instruction-attempt flag it holds moves to another applied proposal of the item that
      raised one, or goes. A risk flag never goes with a revert (FR-16.8): it moves to another
      proposal that raised risk if there is one, and otherwise stays as it is.

    The item's state version goes up, so a pass already running on the item stops without
    applying over the revert (Task 9 review I1).

    None if the proposal is not applied or its item is gone, pending or locked: then nothing
    is changed, so a revert repeated is harmless."""
    row = conn.execute("SELECT item_id FROM proposal WHERE id = ?", (proposal_id,)).fetchone()
    item_id = None if row is None else row["item_id"]
    audit.append(actor=actor, purpose="owner", op="interpret.revert", item_id=item_id)
    with write_tx(conn):
        row = conn.execute(
            "SELECT item_id, status FROM proposal WHERE id = ?", (proposal_id,)
        ).fetchone()
        if row is None or row["status"] != "applied" or not _item_text(conn, row["item_id"])[0]:
            return None
        item_id = row["item_id"]
        unit, restores = _unit(conn, proposal_id, item_id)
        now = _now()
        removed = 0
        for pid in unit:
            removed += conn.execute("DELETE FROM fact WHERE proposal_id = ?", (pid,)).rowcount
            conn.execute("DELETE FROM proposed_action WHERE proposal_id = ?", (pid,))
            conn.execute(
                "UPDATE proposal SET status = 'reverted', reason = ? WHERE id = ?", (REVERTED, pid)
            )
            _change(
                conn,
                actor=actor,
                op="interpret.revert",
                item_id=item_id,
                mechanism="code",
                proposal_id=pid,
            )
        if restores:
            conn.execute(
                "UPDATE proposal SET status = 'applied', superseded_by = NULL "
                "WHERE superseded_by = ?",
                (proposal_id,),
            )
            conn.execute(
                "UPDATE reading SET superseded_at = NULL, superseded_by = NULL "
                "WHERE superseded_by = ?",
                (proposal_id,),
            )
            marks = ",".join("?" * len(unit))
            conn.execute(
                f"UPDATE reading SET superseded_at = ? WHERE item_id = ? "  # noqa: S608
                f"AND superseded_at IS NULL AND id IN (SELECT reading_id FROM proposal "
                f"WHERE id IN ({marks})) AND id NOT IN (SELECT reading_id FROM proposal "
                f"WHERE item_id = ? AND status = 'applied' AND reading_id IS NOT NULL)",
                (now, item_id, *unit, item_id),
            )
            _change(
                conn,
                actor=actor,
                op="interpret.restore",
                item_id=item_id,
                mechanism="code",
                proposal_id=proposal_id,
            )
        _move_flags(conn, item_id, unit)
        conn.execute(
            "INSERT INTO interpret_state (item_id, status, reason, updated_at) "
            "VALUES (?, 'done', ?, ?) ON CONFLICT (item_id) DO UPDATE SET status = 'done', "
            "reason = excluded.reason, next_try_at = NULL, step = NULL, wait_for_settings = 0, "
            "version = version + 1, updated_at = excluded.updated_at",
            (item_id, None if restores else UNDONE, now),
        )
    return Undone(facts_removed=removed)


def _move_flags(conn: sqlite3.Connection, item_id: str, unit: list[str]) -> None:
    """The derive flags held by the reverted proposals `unit` (pre-flight F24, review I1)."""
    marks = ",".join("?" * len(unit))
    held = conn.execute(
        f"SELECT kind FROM item_flag WHERE source = 'derive' "  # noqa: S608
        f"AND item_id = ? AND proposal_id IN ({marks})",
        (item_id, *unit),
    ).fetchall()
    if not held:
        return
    others = conn.execute(
        f"SELECT id, status, body FROM proposal WHERE item_id = ? "  # noqa: S608
        f"AND id NOT IN ({marks}) AND status IN ('applied', 'rejected') "
        f"ORDER BY created_at DESC, id DESC",
        (item_id, *unit),
    ).fetchall()
    for (kind,) in held:
        heir = next(
            (
                o["id"]
                for o in others
                if _raises(o["body"], kind)  # a rejected reply's flags count (review I1)
            ),
            None,
        )
        if heir is not None:
            conn.execute(
                "UPDATE item_flag SET proposal_id = ? "
                "WHERE item_id = ? AND kind = ? AND source = 'derive'",
                (heir, item_id, kind),
            )
        elif kind != "risk":  # a revert never clears a sign of risk
            conn.execute(
                "DELETE FROM item_flag WHERE item_id = ? AND kind = ? AND source = 'derive'",
                (item_id, kind),
            )
