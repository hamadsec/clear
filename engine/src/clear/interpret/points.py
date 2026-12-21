"""The five model points (CON-5.3, CON-5.4). Each is one plain function: bounded input, one call
through `OpenRouter`, no tools, and a reply checked against its schema before anything uses it.

Content is framed as data (NFR-6). A point is handed text or bytes, never an item: the worker
decides what may be read. Errors carry fixed sentences or field paths only, never reply text,
so nothing a model says can reach ops, the audit log or stderr (pre-flight F4).
"""

import base64
import json
import sqlite3
from typing import Any, Literal

from pydantic import ValidationError

from clear.interpret import prompts
from clear.interpret.catalog import allowed
from clear.interpret.openrouter import ModelError, OpenRouter, Reply
from clear.interpret.schemas import (
    KNOWN_NAMES,
    VOCABULARY,
    ChooseOut,
    DeriveProposal,
    ReadingOut,
    derive_wire_schema,
    from_wire,
    strict_json_schema,
)
from clear.interpret.settings import KeySlot
from clear.interpret.spend import estimate_usd

DERIVE_CHUNK_CHARS = 24_000
DERIVE_MAX_CHUNKS = 10
DERIVE_MAX_TOKENS = 4_000
READING_MAX_TOKENS = 8_000
CHOOSE_MAX_TOKENS = 1_000
SEND_MAX_BYTES = 20 * 1024 * 1024  # images, audio and scanned PDFs (pre-flight F31)
CAPTURED_AT_MAX = 40
CHOOSE_MAX_EXCERPTS = 50
CHOOSE_EXCERPT_MAX_CHARS = 4_000
CHOOSE_QUESTION_MAX_CHARS = 2_000
EMBED_MAX_TEXTS = 64
EMBED_TEXT_MAX_CHARS = 8_000

TOO_LARGE = "too large to send in one call"
PHOTO_TYPE = "a photo type the reading model cannot take"
NO_PDF = "the reading model cannot take PDF files"
AUDIO_UNREADABLE = "this recording's format can't be read yet"

# The photo types the reading point is sent (pre-flight F5).
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
# Media type -> OpenRouter `input_audio.format`. Only formats its documentation lists (checked
# 2026-12-21, Task 3 report fact 3). webm is not one: a webm recording is never sent.
AUDIO_FORMATS: dict[str, str] = {
    "audio/mp4": "m4a",  # what iPhone Safari records
    "audio/x-m4a": "m4a",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/ogg": "ogg",
    "audio/aac": "aac",
    "audio/flac": "flac",
}
_SENDABLE_AUDIO = frozenset(AUDIO_FORMATS.values())


class BadProposal(Exception):
    """A derive reply outside 'derive/1' (pre-flight F4). `reply` holds the raw reply, for the
    rejected proposal in holdings only. `reason` names a field path, never a value."""

    def __init__(self, reply: Reply, reason: str) -> None:
        super().__init__(reason)
        self.reply = reply
        self.reason = reason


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


def _data_url(media_type: str, data: bytes) -> str:
    return f"data:{media_type};base64,{base64.b64encode(data).decode('ascii')}"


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
    unknown = "(a key not in derive/1)"
    return ".".join(str(p) if isinstance(p, int) or p in KNOWN_NAMES else unknown for p in loc)


# --- point 1: derive -------------------------------------------------------------------------


def derive(
    or_: OpenRouter, *, item_id: str, digest: str | None, text: str, captured_at: str, chunk: int
) -> tuple[DeriveProposal, Reply]:
    """Facts and flags proposed for one chunk of text. Raises ModelError, or BadProposal for a
    reply outside 'derive/1'."""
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
    reply = or_.call(
        "derive",
        item_id=item_id,
        digest=digest,
        messages=messages,
        schema=derive_wire_schema(),
        estimate_usd=_estimate(
            or_.ops,
            ps.key_slot,
            ps.model,
            input_chars=_chars(messages),
            max_tokens=DERIVE_MAX_TOKENS,
        ),
        max_tokens=DERIVE_MAX_TOKENS,
    )
    try:
        return DeriveProposal.model_validate(from_wire(reply.data)), reply
    except ValidationError as e:
        first = e.errors(include_url=False, include_context=False, include_input=False)[0]
        raise BadProposal(
            reply, f"the reply did not match {VOCABULARY} at {_path(tuple(first['loc']))}"
        ) from None


# --- points 3 and 4: read and transcribe -----------------------------------------------------


def _reading(
    or_: OpenRouter,
    *,
    point: Literal["read", "transcribe"],
    item_id: str,
    digest: str | None,
    prompt: str,
    part: dict[str, Any],
    images: int = 0,
    audio_bytes: int = 0,
    scan: bool = False,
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
        max_tokens=READING_MAX_TOKENS,
    )
    reply = or_.call(
        point,
        item_id=item_id,
        digest=digest,
        messages=messages,
        schema=strict_json_schema(ReadingOut),
        estimate_usd=estimate,
        max_tokens=READING_MAX_TOKENS,
        scan=scan,
    )
    try:
        return ReadingOut.model_validate(reply.data), reply
    except ValidationError:
        raise ModelError("not_json") from None  # counted and retried with backoff (F4)


def read_image(
    or_: OpenRouter, *, item_id: str, digest: str | None, data: bytes, media_type: str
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
    or_: OpenRouter, *, item_id: str, digest: str | None, pdf: bytes, pages: int
) -> tuple[ReadingOut, Reply]:
    """The text of a scanned PDF, read natively by the read point's scan model (pre-flight F2),
    metered as point `read`. Each page counts as an image in the estimate (F31).

    No plugin is sent: zero data retention does not cover plugins. And without `file` input in
    the model's catalog row OpenRouter could fall back to an OCR plugin, so such a model is
    refused here before anything is sent (pre-flight F18)."""
    if pages < 1:
        raise ValueError("a scanned PDF has at least one page")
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
    )


def transcribe(
    or_: OpenRouter, *, item_id: str, digest: str | None, audio: bytes, audio_format: str
) -> tuple[ReadingOut, Reply]:
    """A voice note, transcribed word for word. `audio_format` comes from `audio_format()`."""
    if audio_format not in _SENDABLE_AUDIO:
        raise ModelError("bad_request", reason=AUDIO_UNREADABLE)
    _check_size(audio)
    part = {
        "type": "input_audio",
        "input_audio": {"data": base64.b64encode(audio).decode("ascii"), "format": audio_format},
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


def choose(or_: OpenRouter, *, question: str, excerpts: list[str]) -> list[int]:
    """Which of the excerpts answer the question. A reply naming an excerpt it was not given,
    or one twice, is refused whole: []."""
    if not question or len(question) > CHOOSE_QUESTION_MAX_CHARS:
        raise ValueError(f"a question holds 1 to {CHOOSE_QUESTION_MAX_CHARS} characters")
    if not excerpts or len(excerpts) > CHOOSE_MAX_EXCERPTS:
        raise ValueError(f"choose takes 1 to {CHOOSE_MAX_EXCERPTS} excerpts")
    if any(len(e) > CHOOSE_EXCERPT_MAX_CHARS for e in excerpts):
        raise ValueError(f"an excerpt holds at most {CHOOSE_EXCERPT_MAX_CHARS} characters")
    messages = [
        {"role": "system", "content": prompts.CHOOSE_PROMPT},
        {"role": "user", "content": prompts.choose_user(question, excerpts)},
    ]
    ps = or_.settings.points["choose"]
    reply = or_.call(
        "choose",
        item_id=None,
        digest=None,
        messages=messages,
        schema=strict_json_schema(ChooseOut),
        estimate_usd=_estimate(
            or_.ops,
            ps.key_slot,
            ps.model,
            input_chars=_chars(messages),
            max_tokens=CHOOSE_MAX_TOKENS,
        ),
        max_tokens=CHOOSE_MAX_TOKENS,
    )
    try:
        chosen = ChooseOut.model_validate(reply.data).chosen
    except ValidationError:
        raise ModelError("not_json") from None
    if len(set(chosen)) != len(chosen) or any(not 0 <= i < len(excerpts) for i in chosen):
        return []
    return chosen


# --- point 5: embed --------------------------------------------------------------------------


def embed(or_: OpenRouter, *, texts: list[str]) -> list[list[float]]:
    """One unit-length vector per text."""
    if not texts or len(texts) > EMBED_MAX_TEXTS:
        raise ValueError(f"embed takes 1 to {EMBED_MAX_TEXTS} texts")
    if any(not t or len(t) > EMBED_TEXT_MAX_CHARS for t in texts):
        raise ValueError(f"each text to embed holds 1 to {EMBED_TEXT_MAX_CHARS} characters")
    ps = or_.settings.points["embed"]
    estimate = _estimate(
        or_.ops, ps.key_slot, ps.model, input_chars=sum(map(len, texts)), max_tokens=0
    )
    vectors, _cost = or_.embed(texts=texts, estimate_usd=estimate)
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
