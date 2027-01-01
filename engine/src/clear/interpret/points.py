"""The five model points (CON-5.3, CON-5.4). Each is one plain function: bounded input, one call
through `OpenRouter`, no tools, and a reply checked against its schema before anything uses it.

Content is framed as data (NFR-6). A point is handed text or bytes, never an item: the worker
decides what may be read. Errors carry fixed sentences or field paths only, never reply text,
so nothing a model says can reach ops, the audit log or stderr (pre-flight F4).
"""

import json
import re
import sqlite3
from typing import Any, Literal

from pydantic import ValidationError

from clear.interpret import prompts
from clear.interpret.catalog import allowed
from clear.interpret.openrouter import Blob, ModelError, OpenRouter, Reply
from clear.interpret.schemas import (
    KNOWN_NAMES,
    OWN_FIELDS,
    OWN_FIELDS_ACTION,
    READING_TEXT_MAX,
    VOCABULARY,
    ChooseOut,
    DeriveProposal,
    ReadingOut,
    SummaryOut,
    Unfit,
    derive_wire_schema,
    from_wire,
    strict_json_schema,
)
from clear.interpret.settings import KeySlot
from clear.interpret.spend import estimate_usd

DERIVE_CHUNK_CHARS = 24_000
DERIVE_MAX_CHUNKS = 10
# 0.3.2: twice the largest derive reply that finished in the owner's first full run (3,969 of
# the old 4,000); real notes with many facts ran past 4,000, about 3% of chunks.
DERIVE_MAX_TOKENS = 8_000
READING_MAX_TOKENS = 8_000  # a photo or a recording; a scanned PDF: `scan_max_tokens`
# A scanned PDF's reading: 1,500 tokens a page (the first full run's largest was about 1,200),
# never under READING_MAX_TOKENS. A scan of more than SCAN_MAX_PAGES pages cannot fit one call
# and is never sent (0.3.4): the whole file goes in one call, so the page count is the file's.
SCAN_TOKENS_PER_PAGE = 1_500
SCAN_MAX_PAGES = 42
SCAN_MAX_TOKENS = SCAN_MAX_PAGES * SCAN_TOKENS_PER_PAGE  # 63,000
CHOOSE_MAX_TOKENS = 1_000
SUMMARY_MAX_TOKENS = 600  # three sentences, and the cited numbers
SEND_MAX_BYTES = 20 * 1024 * 1024  # images, audio and scanned PDFs (pre-flight F31)
CAPTURED_AT_MAX = 40
CHOOSE_MAX_EXCERPTS = 50
CHOOSE_EXCERPT_MAX_CHARS = 4_000
CHOOSE_QUESTION_MAX_CHARS = 2_000
EMBED_MAX_TEXTS = 64
EMBED_TEXT_MAX_CHARS = 8_000


def scan_max_tokens(pages: int) -> int:
    """The output budget for reading a scanned PDF of `pages` pages."""
    return min(SCAN_MAX_TOKENS, max(READING_MAX_TOKENS, pages * SCAN_TOKENS_PER_PAGE))


TOO_LARGE = "too large to send in one call"
TOO_LONG = "too long to read in one call"
PHOTO_TYPE = "a photo type the reading model cannot take"
NO_PDF = "the reading model cannot take PDF files"
AUDIO_UNREADABLE = "this recording's format can't be read yet"
# A choose reply naming an excerpt it was not given, or one twice (Phase 4 Task 3): refused
# whole, and said so, never taken as "none answers".
UNCHECKED = "the answer could not be checked"

# The photo types the reading point is sent (pre-flight F5).
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
# Media type -> OpenRouter `input_audio.format`. Only formats its documentation lists (checked
# 2026-12-21, Task 3 report fact 3). webm is not one: a webm recording is never sent.
AUDIO_FORMATS: dict[str, str] = {
    "audio/mp4": "m4a",  # what iPhone Safari records
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/vnd.wave": "wav",
    "audio/ogg": "ogg",
    "audio/aac": "aac",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
}
_SENDABLE_AUDIO = frozenset(AUDIO_FORMATS.values())


class BadProposal(Exception):
    """A derive reply outside the vocabulary (pre-flight F4). `reply` holds the raw reply, for the
    rejected proposal in holdings only. `reason` names a field path, never a value.
    `risk_quotes`: every `flag_risk` found in the reply all the same (FR-16.8)."""

    def __init__(self, reply: Reply, reason: str, risk_quotes: tuple[str, ...] = ()) -> None:
        super().__init__(reason)
        self.reply = reply
        self.reason = reason
        self.risk_quotes = risk_quotes


# --- a sign of risk, found whatever else the reply got wrong (FR-16.8) ------------------------

RISK_QUOTE_MAX = 600
RISK_MAX = 20
# A derive reply is at most DERIVE_MAX_TOKENS tokens, so a genuine one is far shorter than this.
# Only this much of a broken reply's text is looked at, so the work is bounded whatever the
# provider sends (up to the client's 4 MiB reply ceiling).
RISK_SCAN_MAX_CHARS = 512 * 1024
# One token of JSON: a string (closed, or cut off at the end of the text) or a structural mark.
# Everything else (numbers, true, null, white space) is skipped by the search itself.
_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*(?:"|\\?\Z)|[{}\[\]:,]', re.DOTALL)
_QUOTE_TOKEN_MAX = RISK_QUOTE_MAX * 6 + 2  # 600 characters, each up to a six-character escape
# A second signal that does not depend on the quote marks before it being in step: an object
# that opens with "op": "flag_risk". It cannot occur unescaped inside a valid JSON string.
_RISK_OPENING = re.compile(r'\{\s*"op"\s*:\s*"flag_risk"')
_QUOTE_KEY = re.compile(r'"quote"\s*:\s*"')
_QUOTE_AFTER_WINDOW = 400  # characters after the op in which the flag's quote is looked for


def _risk_of(op: object) -> str | None:
    """The quote of one operation when it is a `flag_risk`, cut to RISK_QUOTE_MAX; else None.
    Any other field, odd or missing, is ignored: only `op` decides."""
    if not isinstance(op, dict) or op.get("op") != "flag_risk":
        return None
    quote = op.get("quote")
    return quote[:RISK_QUOTE_MAX] if isinstance(quote, str) else ""


def risk_in_data(data: object) -> tuple[str, ...]:
    """Every `flag_risk` in a parsed reply's operations, at any position, valid or not. A reply
    whose `operations` is not a list is outside the vocabulary and holds no operation to look
    in."""
    ops = data.get("operations") if isinstance(data, dict) else None
    if not isinstance(ops, list):
        return ()
    found = (_risk_of(op) for op in ops)
    return tuple(q for q in found if q is not None)[:RISK_MAX]


def _string(token: str) -> str:
    """A string token's text, cut to RISK_QUOTE_MAX; one cut off at the end of the reply (or
    at _QUOTE_TOKEN_MAX) gives what was read."""
    token = token[:_QUOTE_TOKEN_MAX]
    try:
        whole = json.loads(token)
    except ValueError:
        whole = None
    if isinstance(whole, str):
        return whole[:RISK_QUOTE_MAX]
    body = token[1:]
    for trim in range(7):  # an escape cut in the middle: drop up to six characters
        try:
            text = json.loads('"' + body[: len(body) - trim] + '"')
        except ValueError:
            continue
        return str(text)[:RISK_QUOTE_MAX]
    return ""


class _Obj:
    __slots__ = ("key", "quote", "risk", "value")

    def __init__(self) -> None:
        self.key: str | None = None  # the raw token of the key awaiting its value
        self.value = False  # after the colon: the next token is the key's value
        self.risk: int | None = None  # where its "flag_risk" value starts, once seen
        self.quote: str | None = None


def risk_in_text(text: str) -> tuple[str, ...]:
    """Every object with `"op": "flag_risk"` in a reply's text that is not JSON as a whole,
    such as one cut short at the token limit, with its quote (or as much of it as arrived, or
    ""). One forward pass over the tokens: linear, and bounded by RISK_SCAN_MAX_CHARS.

    Strings are read whole by the tokenizer, so text inside another operation's quote never
    counts. A flag cut off anywhere after its `"op": "flag_risk"` counts. Replies over the
    client's 4 MiB ceiling are refused unread, so there is no text to look in.

    A second, regex signal does not depend on the quote marks before it being in step. The two
    are merged by where each flag's `"flag_risk"` stands (Task 4 N2): a flag found by either
    survives with its quote, and one found by both counts once, with the token pass's quote."""
    found: dict[int, str] = {}
    stack: list[_Obj | None] = []  # None: an array

    def close(frame: _Obj | None) -> None:
        if frame is not None and frame.risk is not None and len(found) < RISK_MAX:
            found.setdefault(frame.risk, frame.quote or "")

    end = min(len(text), RISK_SCAN_MAX_CHARS)
    for m in _TOKEN.finditer(text, 0, end):
        tok = m.group()
        top = stack[-1] if stack else None
        if tok[0] == '"':
            if top is None:
                continue
            if top.value:
                # A value cut off at the end is enough once all of "flag_risk" has arrived.
                cut_risk = tok == '"flag_risk' and m.end() == end
                if top.key == '"op"' and (tok == '"flag_risk"' or cut_risk):
                    top.risk = m.start()
                elif top.key == '"quote"':
                    top.quote = _string(tok)
                top.key, top.value = None, False
            else:
                top.key = tok if len(tok) <= 8 else "-"
        elif tok == ":":
            if top is not None and top.key is not None:
                top.value = True
        elif tok == ",":
            if top is not None:
                top.key, top.value = None, False
        elif tok in "{[":
            if top is not None:
                top.key, top.value = None, False
            stack.append(_Obj() if tok == "{" else None)
        elif stack:  # } or ]
            close(stack.pop())
    while stack:  # cut off: the innermost open object first
        close(stack.pop())
    for at, quote in _risk_openings(text, end):
        found.setdefault(at, quote)
    return tuple(found[at] for at in sorted(found)[:RISK_MAX])


def _risk_openings(text: str, end: int) -> list[tuple[int, str]]:
    """One linear regex search: every `{"op": "flag_risk"` in the first `end` characters, with
    where its `"flag_risk"` starts and the quote that follows it in the next few hundred
    characters, or "". A malformed reply might make this find a flag in what was meant as
    another field's text; that errs toward showing the help route, which FR-16.8 prefers to
    missing a disclosure."""
    out: list[tuple[int, str]] = []
    for m in _RISK_OPENING.finditer(text, 0, end):
        if len(out) >= RISK_MAX:
            break
        at = m.end() - len('"flag_risk"')
        key = _QUOTE_KEY.search(text, m.end(), min(end, m.end() + _QUOTE_AFTER_WINDOW))
        if key is None:
            out.append((at, ""))
            continue
        start = key.end() - 1  # the quote's opening mark
        value = _TOKEN.match(text, start, min(end, start + _QUOTE_TOKEN_MAX))
        out.append((at, _string(value.group()) if value else ""))
    return out


def _media_type(media_type: str) -> str:
    """'Audio/MP4; codecs=…' -> 'audio/mp4'."""
    return media_type.split(";", 1)[0].strip().lower()


def audio_format(media_type: str) -> str:
    """The `input_audio` format for a voice note's media type; any other is never sent."""
    fmt = AUDIO_FORMATS.get(_media_type(media_type))
    if fmt is None:
        raise ModelError("bad_request", reason=AUDIO_UNREADABLE)
    return fmt


def _check_size(data: bytes) -> None:
    if len(data) > SEND_MAX_BYTES:
        raise ModelError("bad_request", reason=TOO_LARGE)


def _data_url(media_type: str, data: bytes) -> Blob:
    """A data URL, encoded only as the request is sent (Task 11 carry)."""
    return Blob(f"data:{media_type};base64,", data)


def _estimate(
    ops: sqlite3.Connection,
    slot: KeySlot,
    model: str,
    *,
    input_chars: int,
    images: int = 0,
    audio_bytes: int = 0,
    max_tokens: int,
) -> float:
    """The call's estimate from the model's catalog row. A model not in the catalog costs 0
    here: `call` refuses it before the cap is checked."""
    row = allowed(ops, slot, model)
    if row is None:
        return 0.0
    return estimate_usd(
        row,
        input_chars=input_chars,
        images=images,
        audio_bytes=audio_bytes,
        max_tokens=max_tokens,
    )


def _chars(messages: list[dict[str, Any]]) -> int:
    total = 0
    for m in messages:
        content = m["content"]
        if isinstance(content, str):
            total += len(content)
        else:
            total += sum(len(p.get("text", "")) for p in content)
    return total


def _path(loc: tuple[int | str, ...]) -> str:
    """A validation error's location, with any name the model made up replaced."""
    unknown = f"(a key not in {VOCABULARY})"
    return ".".join(str(p) if isinstance(p, int) or p in KNOWN_NAMES else unknown for p in loc)


# --- point 1: derive -------------------------------------------------------------------------


class OutsideVocabulary(Exception):
    """A reply outside the vocabulary. `where` is a field path, never a value (pre-flight F4)."""

    def __init__(self, where: str) -> None:
        super().__init__(where)
        self.where = where


_OWN = {"add_fact": OWN_FIELDS, "propose_action": OWN_FIELDS_ACTION}


def _own_field(loc: tuple[int | str, ...], kind: str) -> tuple[int, str, str] | None:
    """(position, field, op) when an error is an add_fact's or a propose_action's own field
    breaking its rule. One of an action's options is its field `options` (the location's fifth
    part is the option's number)."""
    if len(loc) < 4 or loc[0] != "operations" or loc[2] not in _OWN or kind == "extra_forbidden":
        return None
    op, position, name = str(loc[2]), loc[1], loc[3]
    if not isinstance(position, int) or name not in _OWN[op]:
        return None
    if len(loc) != 4 and not (op == "propose_action" and name == "options" and len(loc) == 5):
        return None
    return position, str(name), op


def _derive1_action(wire: Any) -> str | None:
    """The path of the first propose_action in a reply that says 'derive/1', which never had
    one; else None."""
    if not isinstance(wire, dict) or wire.get("vocabulary") != "derive/1":
        return None
    ops = wire.get("operations")
    for i, op in enumerate(ops if isinstance(ops, list) else []):
        if isinstance(op, dict) and op.get("op") == "propose_action":
            return f"operations.{i}"
    return None


def parse_proposal(data: Any) -> DeriveProposal:
    """A derive reply as code checks it. An add_fact or propose_action whose own fields break
    their rules (a confidence out of range or missing, a language not an ISO code, a value too
    long, one option only, ...) is left out and listed in `unfit` (0.3.2, Phase 5). Anything
    else outside the vocabulary (an unknown op, a key not in the wire schema, no type, no
    owed_by, a bad quote, the envelope, a propose_action in a 'derive/1' reply) raises
    OutsideVocabulary with the first such field's path. Nothing of Pydantic's message is kept:
    it carries the reply (pre-flight F4)."""
    wire = from_wire(data) if isinstance(data, dict) else data
    if (where := _derive1_action(wire)) is not None:
        raise OutsideVocabulary(where)
    try:
        return DeriveProposal.model_validate(wire)
    except ValidationError as e:
        errors = e.errors(include_url=False, include_context=False, include_input=False)
    unfit: dict[int, tuple[str, str]] = {}
    for err in errors:
        loc = tuple(err["loc"])
        own = _own_field(loc, err["type"])
        if own is None:
            raise OutsideVocabulary(_path(loc))
        unfit.setdefault(own[0], (own[1], own[2]))
    ops = wire["operations"]  # an op's own field failed, so the envelope holds a list
    kept = [op for i, op in enumerate(ops) if i not in unfit]
    where = ""
    try:
        p = DeriveProposal.model_validate(wire | {"operations": kept})
    except ValidationError as e:  # not expected: every other field passed above
        first = e.errors(include_url=False, include_context=False, include_input=False)[0]
        where = _path(tuple(first["loc"]))
        p = None
    if p is None:
        raise OutsideVocabulary(where)
    p._unfit = tuple(
        Unfit(i, ops[i]["quote"], _occurrence(ops[i].get("occurrence")), field, op)  # type: ignore[arg-type]
        for i, (field, op) in sorted(unfit.items())
    )
    return p


def _occurrence(value: object) -> int:
    """A left-out fact's occurrence for its quote check: its own if valid, else 1."""
    ok = isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 50
    return value if ok else 1  # type: ignore[return-value]


def derive(
    or_: OpenRouter,
    *,
    item_id: str | None,
    digest: str | None,
    text: str,
    captured_at: str,
    chunk: int,
) -> tuple[DeriveProposal, Reply]:
    """Facts, flags and next actions proposed for one chunk of text. Raises ModelError, or
    BadProposal for a reply outside the vocabulary.

    A sign of risk is never lost with the rest of a reply (FR-16.8): on success it is a
    `FlagRisk` operation; on BadProposal, `risk_quotes`; on a ModelError that is cut_short or
    not_json, `ModelError.risk_quotes`. The caller raises the item's risk flag from any of them."""
    if not text or len(text) > DERIVE_CHUNK_CHARS:
        raise ValueError(f"a derive chunk holds 1 to {DERIVE_CHUNK_CHARS} characters")
    if not 0 <= chunk < DERIVE_MAX_CHUNKS:
        raise ValueError(f"an item has at most {DERIVE_MAX_CHUNKS} derive chunks")
    if len(captured_at) > CAPTURED_AT_MAX:
        raise ValueError("the capture time is a UTC timestamp")
    messages = [
        {"role": "system", "content": prompts.DERIVE_PROMPT},
        {"role": "user", "content": prompts.derive_user(text, captured_at)},
    ]
    ps = or_.settings.points["derive"]
    estimate = _estimate(
        or_.ops, ps.key_slot, ps.model, input_chars=_chars(messages), max_tokens=DERIVE_MAX_TOKENS
    )
    try:
        reply = or_.call(
            "derive",
            item_id=item_id,
            digest=digest,
            messages=messages,
            schema=derive_wire_schema(),
            estimate_usd=estimate,
            max_tokens=DERIVE_MAX_TOKENS,
            keep_partial=True,
        )
    except ModelError as e:
        # Cut short or not JSON: look for a sign of risk in what did come back, then drop it.
        partial, e.partial = e.partial, None
        if partial is not None:
            e.risk_quotes = risk_in_text(partial)
        raise
    # Errors are raised after their handler ends, so a ValidationError (which holds the reply)
    # is never chained to what leaves a point (pre-flight F4).
    try:
        return parse_proposal(reply.data), reply
    except OutsideVocabulary as e:
        where = e.where
    raise BadProposal(
        reply, f"the reply did not match {VOCABULARY} at {where}", risk_in_data(reply.data)
    )


# --- points 3 and 4: read and transcribe -----------------------------------------------------


def _reading(
    or_: OpenRouter,
    *,
    point: Literal["read", "transcribe"],
    item_id: str | None,
    digest: str | None,
    prompt: str,
    part: dict[str, Any],
    images: int = 0,
    audio_bytes: int = 0,
    scan: bool = False,
    max_tokens: int = READING_MAX_TOKENS,
) -> tuple[ReadingOut, Reply]:
    messages = [{"role": "user", "content": [{"type": "text", "text": prompt}, part]}]
    ps = or_.settings.points[point]
    model = (ps.scan_model or ps.model) if scan else ps.model
    estimate = _estimate(
        or_.ops,
        ps.key_slot,
        model,
        input_chars=_chars(messages),
        images=images,
        audio_bytes=audio_bytes,
        max_tokens=max_tokens,
    )
    try:
        reply = or_.call(
            point,
            item_id=item_id,
            digest=digest,
            messages=messages,
            schema=strict_json_schema(ReadingOut),
            estimate_usd=estimate,
            max_tokens=max_tokens,
            scan=scan,
        )
    except ModelError as e:
        if e.kind != "cut_short" or max_tokens < SCAN_MAX_TOKENS:
            raise
        too_long = True  # cut short at the largest budget: a retry would end the same (0.3.4)
    else:
        too_long = False
    if too_long:
        raise ModelError("bad_request", reason=TOO_LONG)  # failed at once, never retried
    try:
        return ReadingOut.model_validate(reply.data), reply
    except ValidationError:
        pass
    text = reply.data.get("text") if isinstance(reply.data, dict) else None
    if isinstance(text, str) and len(text) > READING_TEXT_MAX:
        raise ModelError("bad_request", reason=TOO_LONG)  # no retry could be accepted
    raise ModelError("not_json")  # counted and retried with backoff (F4)


def read_image(
    or_: OpenRouter, *, item_id: str | None, digest: str | None, data: bytes, media_type: str
) -> tuple[ReadingOut, Reply]:
    """The text in a photo, transcribed."""
    kind = _media_type(media_type)
    if kind not in IMAGE_TYPES:
        raise ModelError("bad_request", reason=PHOTO_TYPE)
    _check_size(data)
    part = {"type": "image_url", "image_url": {"url": _data_url(kind, data)}}
    return _reading(
        or_,
        point="read",
        item_id=item_id,
        digest=digest,
        prompt=prompts.reading_text(prompts.READ_PROMPT, "image"),
        part=part,
        images=1,
    )


def read_scan(
    or_: OpenRouter, *, item_id: str | None, digest: str | None, pdf: bytes, pages: int
) -> tuple[ReadingOut, Reply]:
    """The text of a scanned PDF, read natively by the read point's scan model (pre-flight F2),
    metered as point `read`. Each page counts as an image in the estimate (F31), and the output
    budget grows with the pages (`scan_max_tokens`, 0.3.2).

    No plugin is sent: zero data retention does not cover plugins. And without `file` input in
    the model's catalog row OpenRouter could fall back to an OCR plugin, so such a model is
    refused here before anything is sent (pre-flight F18)."""
    if pages < 1:
        raise ValueError("a scanned PDF has at least one page")
    if pages > SCAN_MAX_PAGES:
        raise ModelError("bad_request", reason=TOO_LONG)  # nothing sent (0.3.4)
    _check_size(pdf)
    ps = or_.settings.points["read"]
    row = allowed(or_.ops, ps.key_slot, ps.scan_model or ps.model)
    if row is None:
        raise ModelError("refused")
    try:
        modalities = json.loads(row["input_modalities"])
    except ValueError, TypeError:
        modalities = []
    if not isinstance(modalities, list) or "file" not in modalities:
        raise ModelError("refused", reason=NO_PDF)
    part = {
        "type": "file",
        "file": {"filename": "document.pdf", "file_data": _data_url("application/pdf", pdf)},
    }
    return _reading(
        or_,
        point="read",
        item_id=item_id,
        digest=digest,
        prompt=prompts.reading_text(prompts.READ_PROMPT, "document"),
        part=part,
        images=pages,
        scan=True,
        max_tokens=scan_max_tokens(pages),
    )


def transcribe(
    or_: OpenRouter, *, item_id: str | None, digest: str | None, audio: bytes, audio_format: str
) -> tuple[ReadingOut, Reply]:
    """A voice note, transcribed word for word. `audio_format` comes from `audio_format()`."""
    if audio_format not in _SENDABLE_AUDIO:
        raise ModelError("bad_request", reason=AUDIO_UNREADABLE)
    _check_size(audio)
    part = {
        "type": "input_audio",
        "input_audio": {"data": Blob("", audio), "format": audio_format},
    }
    return _reading(
        or_,
        point="transcribe",
        item_id=item_id,
        digest=digest,
        prompt=prompts.reading_text(prompts.TRANSCRIBE_PROMPT, "recording"),
        part=part,
        audio_bytes=len(audio),
    )


# --- point 2: choose -------------------------------------------------------------------------


def _check_excerpts(question: str, excerpts: list[str]) -> None:
    if not question or len(question) > CHOOSE_QUESTION_MAX_CHARS:
        raise ValueError(f"a question holds 1 to {CHOOSE_QUESTION_MAX_CHARS} characters")
    if not excerpts or len(excerpts) > CHOOSE_MAX_EXCERPTS:
        raise ValueError(f"choose takes 1 to {CHOOSE_MAX_EXCERPTS} excerpts")
    if any(len(e) > CHOOSE_EXCERPT_MAX_CHARS for e in excerpts):
        raise ValueError(f"an excerpt holds at most {CHOOSE_EXCERPT_MAX_CHARS} characters")


def _choose_call(
    or_: OpenRouter,
    system: str,
    question: str,
    excerpts: list[str],
    schema: dict[str, Any],
    max_tokens: int,
) -> Reply:
    """One call of point `choose`: the excerpts framed as data, each in its own frame."""
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": prompts.choose_user(question, excerpts)},
    ]
    ps = or_.settings.points["choose"]
    return or_.call(
        "choose",
        item_id=None,
        digest=None,
        messages=messages,
        schema=schema,
        estimate_usd=_estimate(
            or_.ops, ps.key_slot, ps.model, input_chars=_chars(messages), max_tokens=max_tokens
        ),
        max_tokens=max_tokens,
    )


def choose(or_: OpenRouter, *, question: str, excerpts: list[str]) -> list[int]:
    """Which of the excerpts answer the question, best first; [] when none does. A reply
    naming an excerpt it was not given, or one twice, is refused whole: ModelError("not_json")
    with the reason UNCHECKED (Phase 4 Task 3)."""
    _check_excerpts(question, excerpts)
    reply = _choose_call(
        or_,
        prompts.CHOOSE_PROMPT,
        question,
        excerpts,
        strict_json_schema(ChooseOut),
        CHOOSE_MAX_TOKENS,
    )
    chosen: list[int] | None = None
    try:
        chosen = ChooseOut.model_validate(reply.data).chosen
    except ValidationError:
        chosen = None
    if chosen is None:
        raise ModelError("not_json")
    if len(set(chosen)) != len(chosen) or any(not 0 <= i < len(excerpts) for i in chosen):
        raise ModelError("not_json", reason=UNCHECKED)
    return chosen


def summarise(or_: OpenRouter, *, question: str, excerpts: list[str]) -> SummaryOut:
    """A short answer written from the excerpts, metered as point `choose` (Architecture 6.6:
    the second step of point 2; no sixth point). Only on the owner's request. The reply is
    checked against its schema here, and against the quotes by `clear.search.check` before
    anything shows it; it is never stored."""
    _check_excerpts(question, excerpts)
    reply = _choose_call(
        or_,
        prompts.SUMMARY_PROMPT,
        question,
        excerpts,
        strict_json_schema(SummaryOut),
        SUMMARY_MAX_TOKENS,
    )
    out: SummaryOut | None = None
    try:
        out = SummaryOut.model_validate(reply.data)
    except ValidationError:
        out = None
    if out is None:
        raise ModelError("not_json")
    return out


# --- point 5: embed --------------------------------------------------------------------------


def embed(or_: OpenRouter, *, texts: list[str], item_id: str | None = None) -> list[list[float]]:
    """One unit-length vector per text. `item_id`: the one item all the texts come from (named
    in the audit line, Phase 3 T3 M7), else None."""
    if not texts or len(texts) > EMBED_MAX_TEXTS:
        raise ValueError(f"embed takes 1 to {EMBED_MAX_TEXTS} texts")
    if any(not t or len(t) > EMBED_TEXT_MAX_CHARS for t in texts):
        raise ValueError(f"each text to embed holds 1 to {EMBED_TEXT_MAX_CHARS} characters")
    ps = or_.settings.points["embed"]
    estimate = _estimate(
        or_.ops, ps.key_slot, ps.model, input_chars=sum(map(len, texts)), max_tokens=0
    )
    vectors, _cost = or_.embed(texts=texts, estimate_usd=estimate, item_id=item_id)
    return vectors


# --- chunks ----------------------------------------------------------------------------------


def chunks(text: str) -> list[tuple[int, str]]:
    """(start offset, piece) covering the text in order, each piece at most DERIVE_CHUNK_CHARS,
    at most DERIVE_MAX_CHUNKS of them. A piece ends at the last paragraph break in reach, else
    at the last whitespace, else at the limit (pre-flight F21). Text past the last chunk is not
    covered; the caller says so."""
    out: list[tuple[int, str]] = []
    pos = 0
    while pos < len(text) and len(out) < DERIVE_MAX_CHUNKS:
        end = pos + DERIVE_CHUNK_CHARS
        if end >= len(text):
            end = len(text)
        else:
            window = text[pos:end]
            brk = window.rfind("\n\n")
            if brk > 0:
                end = pos + brk + 2
            else:
                space = max(window.rfind(c) for c in (" ", "\n", "\t"))
                if space > 0:
                    end = pos + space + 1
        out.append((pos, text[pos:end]))
        pos = end
    return out
