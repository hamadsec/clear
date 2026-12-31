"""The one OpenRouter client. Every model call in Clear goes through `OpenRouter.call` or
`OpenRouter.embed`, and this is the only module that imports httpx.

Each call, in order: the point is on, its slot has a usable key, the model is in that slot's
catalog, and the monthly cap has room for the call's estimate (FR-19.7, NFR-9.1). The estimate
is held in a `model_call` row in the same transaction as the cap check, so calls that run at the
same time cannot pass the cap together. Then an audit line (NFR-5.3), then the request with the
provider policy (owner decision D1 b), then the row is finished with the outcome and the cost.

Nothing here logs. No key, prompt, reply or provider error text is stored or raised: rows and
errors hold identifiers, model names, costs, times and error kinds only.
"""

import base64
import json
import math
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NoReturn

import httpx

from clear.audit import AuditLog
from clear.config import OPENROUTER_BASE_URL, Config
from clear.db import write_tx
from clear.interpret.catalog import allowed
from clear.interpret.settings import InterpretSettings, KeySlot, Point, PointSetting, read_key
from clear.interpret.spend import month_spent

# What a caller may hand the client instead of the network (tests); httpx stays in this module.
Transport = httpx.BaseTransport
BASE_URL = OPENROUTER_BASE_URL  # [interpret] base_url in clear.toml overrides (tests, stub)
TIMEOUT_S = 120.0  # the whole request, from sending to the last byte of the reply
# Each reply is read as it arrives and stopped at a ceiling, so a huge or endless reply cannot
# run the worker out of memory. A chat reply is at most a few thousand tokens of JSON; an
# embeddings reply is 768 numbers per text (about 16 KB as text each); the model list is the
# account's whole catalog, a few MB today.
CHAT_REPLY_MAX_BYTES = 4 * 1024 * 1024
EMBED_REPLY_MAX_BYTES = 16 * 1024 * 1024
LIST_REPLY_MAX_BYTES = 32 * 1024 * 1024
EMBED_DIMENSIONS = 768  # Architecture 8.2
# Phase 4 Task 2: a vector of another length is refused, never truncated or padded.
WRONG_SIZE = "the embedding model returned vectors of the wrong size"
ERROR_TEXT_MAX = 200
RETRY_AFTER_MAX_S = 86_400.0
AUDIT_ACTOR = "worker"

_clock = time.monotonic  # tests move it on

ErrorKind = Literal[
    "no_key",
    "key_invalid",
    "out_of_credit",
    "rate_limited",
    "refused",
    "bad_request",
    "unavailable",
    "cut_short",
    "not_json",
    "cap_reached",
    "disabled",  # pre-flight F5: the point is switched off
]

SENTENCES: dict[ErrorKind, str] = {
    "no_key": "there is no key for this point",
    "key_invalid": "the key was not accepted",
    "out_of_credit": "the account is out of credit",
    "rate_limited": "the provider asked Clear to slow down",
    "refused": "the account does not allow this model, or refused this request",
    "bad_request": "the provider would not take this request",
    "unavailable": "the provider could not be reached or did not answer",
    "cut_short": "the reply was cut short",
    "not_json": "the reply was not in the expected form",
    "cap_reached": "the monthly limit leaves no room for this call, or no limit is set",
    "disabled": "this point is switched off",
}

_KEY_SHAPES = re.compile(r"sk-or-[A-Za-z0-9_\-]*|Bearer\s+\S+", re.IGNORECASE)


def redact(text: str) -> str:
    """Removes anything shaped like a key ("sk-or-…", "Bearer …")."""
    return _KEY_SHAPES.sub("[redacted]", text)


class ModelError(Exception):
    """A call that did not give a usable reply. The message is a fixed plain sentence, never
    provider text, so it can never carry a key or content. `reason` is a fixed sentence from
    Clear's own code (a model point's refusal before sending), used instead of the kind's."""

    def __init__(
        self,
        kind: ErrorKind,
        retry_after_s: float | None = None,
        status: int | None = None,
        *,
        reason: str | None = None,
    ) -> None:
        message = reason or SENTENCES[kind] + (f" (HTTP {status})" if status is not None else "")
        super().__init__(redact(message)[:ERROR_TEXT_MAX])
        self.kind: ErrorKind = kind
        self.retry_after_s = retry_after_s
        # A reply cut short or not JSON: its text, for a model point to look in for a sign of
        # risk (FR-16.8) before dropping it. Content: never put in a message, row or log.
        self.partial: str | None = None
        # Set by the derive point: the quotes of every `flag_risk` found in `partial`.
        self.risk_quotes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Reply:
    data: dict[str, Any]
    model: str
    provider: str | None
    cost_usd: float
    seconds: float


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _now() -> str:
    return _stamp(datetime.now(UTC))


# Transport failures before any byte of the request left: nothing can have been billed.
_NOT_SENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.UnsupportedProtocol,
    httpx.ProxyError,
)


def _kind_for_status(status: int) -> ErrorKind:
    if status == 401:
        return "key_invalid"
    if status == 402:
        return "out_of_credit"
    if status == 429:
        return "rate_limited"
    if status in (403, 404):  # 403: a guardrail block or moderation flag (OpenRouter docs)
        return "refused"
    if status == 408:  # the request timed out: worth trying again, like a 5xx
        return "unavailable"
    if 400 <= status < 500:
        return "bad_request"
    return "unavailable"


def _retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("retry-after")
    try:
        value = float(raw) if raw is not None else math.nan
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return min(value, RETRY_AFTER_MAX_S)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _tokens(usage: dict[str, Any], key: str) -> int | None:
    value = usage.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


# --- the request body, written as it is sent (Task 11 carry) ----------------------------------

_BLOB_PREFIX = re.compile(r"[A-Za-z0-9:;/,.+=-]*")  # needs no JSON escaping
_BLOB_STEP = 3 * 64 * 1024  # bytes of the file per piece: 256 KiB of base64


@dataclass(frozen=True, eq=False)
class Blob:
    """A JSON string, `prefix` and then `data` in base64, put into a request body in place of
    building it. The body is written as it is sent, a few hundred KiB at a time, so a file
    is held once, as its own bytes, and never also as base64 text, JSON text and JSON bytes
    (the worker held about 9 times a sent file, Task 11)."""

    prefix: str
    data: bytes

    def __post_init__(self) -> None:
        if not _BLOB_PREFIX.fullmatch(self.prefix):
            raise ValueError("a blob's prefix must need no JSON escaping")

    def size(self) -> int:
        return 2 + len(self.prefix) + 4 * ((len(self.data) + 2) // 3)

    def pieces(self) -> Iterator[bytes]:
        yield b'"' + self.prefix.encode("ascii")
        view = memoryview(self.data)
        for start in range(0, len(view), _BLOB_STEP):
            yield base64.b64encode(view[start : start + _BLOB_STEP])
        yield b'"'


def _encode_body(body: dict[str, Any]) -> tuple[int, bytes | Iterator[bytes]]:
    """The body's exact length, and its bytes: whole when it holds no Blob, else as pieces.
    The JSON is that of `json.dumps` with each Blob's string in its place."""
    blobs: list[Blob] = []
    nonce = uuid.uuid4().hex

    def swap(value: Any) -> Any:
        if isinstance(value, Blob):
            blobs.append(value)
            return f"\x00{nonce}:{len(blobs) - 1}\x00"
        if isinstance(value, dict):
            return {k: swap(v) for k, v in value.items()}
        if isinstance(value, list):
            return [swap(v) for v in value]
        return value

    text = json.dumps(swap(body), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if not blobs:
        whole = text.encode("utf-8")
        return len(whole), whole
    parts: list[bytes | Blob] = []
    rest = text
    for n, blob in enumerate(blobs):
        # A control character is always escaped by json.dumps, so this marker, with its
        # random nonce, cannot also stand in any text of the body.
        head, sep, rest = rest.partition(json.dumps(f"\x00{nonce}:{n}\x00"))
        if not sep:
            raise ValueError("a blob could not be placed in the request body")
        parts += [head.encode("utf-8"), blob]
    parts.append(rest.encode("utf-8"))
    del text, rest
    length = sum(p.size() if isinstance(p, Blob) else len(p) for p in parts)

    def stream() -> Iterator[bytes]:
        for p in parts:
            if isinstance(p, Blob):
                yield from p.pieces()
            elif p:
                yield p

    return length, stream()


class _Overrun(Exception):
    """A reply read past the deadline ('unavailable') or past its size ceiling ('not_json')."""

    def __init__(self, kind: ErrorKind) -> None:
        self.kind: ErrorKind = kind


@dataclass
class _Got:
    status: int
    headers: httpx.Headers
    body: bytes


def _json(raw: bytes | str) -> Any:
    """Parse JSON; a malformed or deeply nested text is `not_json` (never RecursionError).
    Raised outside the handler, so the parser's error (which holds the text) is not chained."""
    try:
        return json.loads(raw)
    except ValueError, RecursionError:
        pass
    raise _Bad("not_json")


class _Bad(Exception):
    """A 200 reply that is not usable. `partial` is the reply's text when it had some: an
    attribute only, never in `args`, and taken off before any other error is raised."""

    def __init__(self, kind: ErrorKind, reason: str | None = None) -> None:
        super().__init__(kind)
        self.kind: ErrorKind = kind
        self.partial: str | None = None
        self.reason = reason  # a fixed sentence of Clear's own, never reply text


def _bad_with_text(kind: ErrorKind, text: str) -> _Bad:
    bad = _Bad(kind)
    bad.partial = text
    return bad


@dataclass
class _Sent:
    body: dict[str, Any]
    cost_usd: float
    cost_basis: str
    provider: str | None
    seconds: float


class OpenRouter:
    def __init__(
        self,
        cfg: Config,
        ops: sqlite3.Connection,
        audit: AuditLog,
        settings: InterpretSettings,
        *,
        transport: Transport | None = None,
        secrets: Path = Path("/run/secrets"),
    ) -> None:
        self.cfg = cfg
        self.ops = ops
        self.audit = audit
        self.settings = settings
        self._secrets = secrets
        self._http = httpx.Client(
            base_url=cfg.interpret_base_url,
            transport=transport,
            timeout=TIMEOUT_S,
            follow_redirects=False,  # the key goes only to the configured address (FR-19.3)
            trust_env=False,  # no proxy or .netrc from the environment sees the key
        )

    def close(self) -> None:
        self._http.close()

    def key(self, slot: KeySlot) -> str | None:
        return read_key(slot, self._secrets)

    # --- the account's model list (not metered, sends no content) ----------------------------

    def list_models(self, slot: KeySlot, *, embeddings: bool = False) -> list[dict[str, Any]]:
        """GET /models/user (the models this key's account allows), or /embeddings/models."""
        key = self.key(slot)
        if key is None:
            raise ModelError("no_key")
        path = "/embeddings/models" if embeddings else "/models/user"
        try:
            got = self._fetch("GET", path, key, LIST_REPLY_MAX_BYTES)
        except httpx.TransportError:
            raise ModelError("unavailable") from None
        except _Overrun as o:
            raise ModelError(o.kind) from None
        if got.status != 200:
            kind = _kind_for_status(got.status)
            self._mark_key(slot, kind)
            raise ModelError(kind, _retry_after(got.headers), got.status)
        try:
            reply = _json(got.body)
        except _Bad:
            raise ModelError("not_json") from None
        data = reply.get("data") if isinstance(reply, dict) else None
        if not isinstance(data, list):
            raise ModelError("not_json")
        return [m for m in data if isinstance(m, dict)]

    def _fetch(
        self, method: str, path: str, key: str, limit: int, body: dict[str, Any] | None = None
    ) -> _Got:
        """One request, its reply read as it arrives. Raises _Overrun past `limit` bytes or
        past TIMEOUT_S in all (checked at each chunk; a silent connection is cut by httpx's own
        120 s read timeout, so no request outlives twice TIMEOUT_S). An error reply's body is
        never read: nothing in it is used."""
        deadline = _clock() + TIMEOUT_S
        headers = {"Authorization": f"Bearer {key}", "Accept-Encoding": "identity"}
        content: bytes | Iterator[bytes] | None = None
        if body is not None:
            length, content = _encode_body(body)
            # The exact length: the body is sent as it is written, but never chunked.
            headers |= {"Content-Type": "application/json", "Content-Length": str(length)}
        with self._http.stream(method, path, content=content, headers=headers) as response:
            if response.status_code != 200:
                return _Got(response.status_code, response.headers, b"")
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise _Overrun("not_json")  # never decompressed: no decompression bomb
            length = response.headers.get("content-length")
            if length is not None and length.isdigit() and int(length) > limit:
                raise _Overrun("not_json")
            buf = bytearray()
            # iter_bytes decodes nothing here: any content encoding but identity is refused above.
            for chunk in response.iter_bytes():
                buf += chunk
                if len(buf) > limit:
                    raise _Overrun("not_json")
                if _clock() > deadline:
                    raise _Overrun("unavailable")
            return _Got(200, response.headers, bytes(buf))

    def set_key_status(self, slot: KeySlot, state: str) -> None:
        with write_tx(self.ops):
            self._set_key_status(slot, state)

    def _set_key_status(self, slot: KeySlot, state: str) -> None:
        self.ops.execute(
            "INSERT INTO key_status (key_slot, state, checked_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key_slot) DO UPDATE SET state = excluded.state, "
            "checked_at = excluded.checked_at",
            (slot, state, _now()),
        )

    def _mark_key(self, slot: KeySlot, kind: ErrorKind) -> None:
        state = {"key_invalid": "invalid", "out_of_credit": "out_of_credit"}.get(kind)
        if state is not None:
            self.set_key_status(slot, state)

    # --- metered calls -----------------------------------------------------------------------

    def call(
        self,
        point: Point,
        *,
        item_id: str | None,
        digest: str | None,
        messages: list[dict[str, Any]],
        schema: dict[str, Any] | None,
        estimate_usd: float,
        plugins: list[dict[str, Any]] | None = None,
        max_tokens: int,
        scan: bool = False,
        keep_partial: bool = False,
    ) -> Reply:
        """Chat completions, with the reply parsed as one JSON object.

        `scan`: the read point's model for scanned PDFs (`scan_model`, pre-flight F2), or its
        own model when none is set. Metered, checked and recorded as point `read`.

        `keep_partial`: on a reply cut short or not JSON, put its text on `ModelError.partial`
        (the derive point looks in it for a sign of risk). Off, no reply text leaves here."""
        if point == "embed":
            raise ValueError("the embed point is called through embed()")
        if plugins and self.settings.policy.zdr:
            # Zero data retention "does not apply to plugins and tools you choose to enable"
            # (OpenRouter docs, checked 2026-12-21). Refused before anything is held or sent.
            raise ModelError("bad_request")
        ps = self.settings.points[point]
        if scan:
            if point != "read":
                raise ValueError("only the read point has a model for scanned PDFs")
            ps = replace(ps, model=ps.scan_model or ps.model)
        body: dict[str, Any] = {
            "model": ps.model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": max_tokens,
            "provider": self._provider(),
        }
        if schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": point, "strict": True, "schema": schema},
            }
        if plugins:
            body["plugins"] = plugins
        if (reasoning := self._reasoning(ps)) is not None:
            body["reasoning"] = reasoning
        sent, data = self._metered(
            point,
            ps,
            "/chat/completions",
            body,
            item_id,
            digest,
            estimate_usd,
            _chat_data,
            CHAT_REPLY_MAX_BYTES,
            keep_partial=keep_partial,
        )
        model = sent.body.get("model")
        return Reply(
            data=data,
            model=model if isinstance(model, str) else ps.model,
            provider=sent.provider,
            cost_usd=sent.cost_usd,
            seconds=sent.seconds,
        )

    def embed(
        self, *, texts: list[str], estimate_usd: float, item_id: str | None = None
    ) -> tuple[list[list[float]], float]:
        """One vector per text, EMBED_DIMENSIONS long and of unit length (Architecture 8.2:
        sqlite-vec compares by straight-line distance). `item_id`: the one item whose text is
        sent, named in the audit line and the call's row (None for several, or a question).
        A vector of another length is refused: ModelError("bad_request"), reason WRONG_SIZE."""
        ps = self.settings.points["embed"]
        body: dict[str, Any] = {
            "model": ps.model,
            "input": texts,
            "dimensions": EMBED_DIMENSIONS,
            "encoding_format": "float",
            "provider": self._provider(),
        }

        def vectors(reply: dict[str, Any]) -> list[list[float]]:
            return _embed_vectors(reply, len(texts))

        sent, out = self._metered(
            "embed",
            ps,
            "/embeddings",
            body,
            item_id,
            None,
            estimate_usd,
            vectors,
            EMBED_REPLY_MAX_BYTES,
        )
        return out, sent.cost_usd

    def _reasoning(self, ps: PointSetting) -> dict[str, Any] | None:
        """The reasoning control for the point's model, from its catalog row; None when the
        model takes none (OpenRouter reasoning docs, checked 2026-12-26).

        Reasoning tokens are output tokens: billed as such and counted against `max_tokens`,
        so the call's estimate (`max_tokens` at the completion price) already covers them.
        `exclude`: the reasoning text is left out of the reply; it is not used, and it is
        content. With `require_parameters` a provider that cannot take the control is not
        chosen, so it is never silently ignored."""
        row = allowed(self.ops, ps.key_slot, ps.model)
        effort = row["reasoning_effort"] if row is not None else None
        return {"effort": effort, "exclude": True} if isinstance(effort, str) else None

    def _provider(self) -> dict[str, Any]:
        """The provider policy from settings (owner decision D1), on every request."""
        pol = self.settings.policy
        provider: dict[str, Any] = {}
        if pol.zdr:
            provider["zdr"] = True
        if pol.data_collection == "deny":
            provider["data_collection"] = "deny"
        if pol.ignore:
            provider["ignore"] = list(pol.ignore)
        provider["require_parameters"] = True
        return provider

    def _record(self, point: Point, ps: PointSetting, item_id: str | None, **cols: Any) -> None:
        values = {
            "id": str(uuid.uuid7()),
            "at": _now(),
            "point": point,
            "key_slot": ps.key_slot,
            "model": ps.model,
            "item_id": item_id,
            "seconds": 0.0,
        } | cols
        names = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        self.ops.execute(
            f"INSERT INTO model_call ({names}) VALUES ({marks})",  # noqa: S608 - fixed names
            tuple(values.values()),
        )

    def _refuse_unsent(
        self, point: Point, ps: PointSetting, item_id: str | None, kind: ErrorKind, outcome: str
    ) -> NoReturn:
        with write_tx(self.ops):
            self._record(
                point,
                ps,
                item_id,
                outcome=outcome,
                error_class=kind,
                cost_usd=0.0,
                cost_basis="none",
            )
        raise ModelError(kind)

    def _reserve(self, point: Point, ps: PointSetting, item_id: str | None, estimate: float) -> str:
        """Check the cap and hold the estimate in one transaction; returns the row id."""
        call_id = str(uuid.uuid7())
        with write_tx(self.ops):
            cap = self.settings.cap_usd
            spent = month_spent(self.ops, tz=self.cfg.timezone, now=datetime.now(UTC))
            if cap is None or spent + estimate > cap:
                raise ModelError("cap_reached")  # rolls back: no row while paused (F15)
            self._record(
                point,
                ps,
                item_id,
                id=call_id,
                outcome="failed",
                error_class="in_flight",
                cost_usd=estimate,
                cost_basis="estimated",
            )
        return call_id

    def _finish(self, call_id: str, slot: KeySlot, *, ok_key: bool = False, **cols: Any) -> None:
        sets = ", ".join(f"{name} = ?" for name in cols)
        with write_tx(self.ops):
            self.ops.execute(
                f"UPDATE model_call SET {sets} WHERE id = ?",  # noqa: S608 - fixed names
                (*cols.values(), call_id),
            )
            if ok_key:
                self.ops.execute(
                    "UPDATE key_status SET state = 'ok', checked_at = ? "
                    "WHERE key_slot = ? AND state != 'ok'",
                    (_now(), slot),
                )

    def _metered[T](
        self,
        point: Point,
        ps: PointSetting,
        path: str,
        body: dict[str, Any],
        item_id: str | None,
        digest: str | None,
        estimate: float,
        parse: Callable[[dict[str, Any]], T],
        limit: int,
        *,
        keep_partial: bool = False,
    ) -> tuple[_Sent, T]:
        if isinstance(estimate, bool) or not isinstance(estimate, int | float):
            raise ValueError("the estimate must be a number of US dollars")
        if not math.isfinite(estimate) or estimate < 0:
            raise ValueError("the estimate must be a finite, non-negative number of US dollars")
        estimate = float(estimate)
        slot = ps.key_slot
        # 1. The point, the key, the key's state, the catalog. Nothing is sent otherwise.
        if not ps.enabled:
            self._refuse_unsent(point, ps, item_id, "disabled", "not_sent")
        key = self.key(slot)
        if key is None:
            raise ModelError("no_key")  # a pause: no row (F15)
        state = self.ops.execute(
            "SELECT state FROM key_status WHERE key_slot = ?", (slot,)
        ).fetchone()
        if state is not None and state["state"] == "invalid":
            raise ModelError("key_invalid")  # a pause: no row (F15)
        if allowed(self.ops, slot, ps.model) is None:
            self._refuse_unsent(point, ps, item_id, "refused", "refused")
        # 2. The cap, with the estimate held against it.
        call_id = self._reserve(point, ps, item_id, estimate)
        # 3. Where content has been (NFR-5.3): identifiers only.
        try:
            self.audit.append(
                actor=AUDIT_ACTOR,
                purpose=f"interpret:{point}",
                op="interpret.send",
                item_id=item_id,
                digest=digest,
            )
        except BaseException:
            self._finish(
                call_id, slot, outcome="not_sent", error_class=None, cost_usd=0.0, cost_basis="none"
            )
            raise
        # 4. Send. No database transaction is open here.
        started = time.monotonic()

        def fail(
            kind: ErrorKind,
            outcome: str,
            cost: float,
            basis: str,
            *,
            retry_after: float | None = None,
            status: int | None = None,
            provider: str | None = None,
            prompt: int | None = None,
            completion: int | None = None,
            partial: str | None = None,
            reason: str | None = None,
        ) -> NoReturn:
            self._finish(
                call_id,
                slot,
                outcome=outcome,
                error_class=kind,
                cost_usd=cost,
                cost_basis=basis,
                provider=provider,
                seconds=time.monotonic() - started,
                prompt_tokens=prompt,
                completion_tokens=completion,
            )
            err = ModelError(kind, retry_after, status, reason=reason)
            err.partial = partial
            raise err

        # Every failure below is raised after its handler has ended, so no error is chained to
        # a ModelError: nothing a reply or the transport held can ride along (pre-flight F4).
        sent_fail: tuple[ErrorKind, str, float, str] | None = None
        got: _Got | None = None
        try:
            got = self._fetch("POST", path, key, limit, body)
        except _NOT_SENT:
            sent_fail = ("unavailable", "not_sent", 0.0, "none")
        except httpx.TransportError:
            # A timeout or a lost connection after the body was sent: it may have been billed.
            sent_fail = ("unavailable", "failed", estimate, "estimated")
        except _Overrun as o:
            # Past the deadline or the size ceiling: sent, so it may have been billed.
            sent_fail = (o.kind, "failed", estimate, "estimated")
        if sent_fail is not None or got is None:
            fail(*(sent_fail or ("unavailable", "failed", estimate, "estimated")))
        # 5. The outcome. An error status is not billed (pre-flight F14).
        if got.status != 200:
            kind = _kind_for_status(got.status)
            self._mark_key(slot, kind)
            retry = (
                _retry_after(got.headers)
                if kind in ("rate_limited", "unavailable", "out_of_credit")
                else None
            )
            fail(
                kind,
                "refused" if kind == "refused" else "failed",
                0.0,
                "none",
                retry_after=retry,
                status=got.status,
            )
        # 6. A 200: the reported cost, or the estimate when none is reported.
        reply: Any = None
        try:
            reply = _json(got.body)
        except _Bad:
            reply = None
        if not isinstance(reply, dict):
            fail("not_json", "failed", estimate, "estimated")
        usage = reply.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        reported = _number(usage.get("cost"))
        cost, basis = (reported, "reported") if reported is not None else (estimate, "estimated")
        raw_provider = reply.get("provider")
        provider = redact(raw_provider)[:100] if isinstance(raw_provider, str) else None
        prompt, completion = _tokens(usage, "prompt_tokens"), _tokens(usage, "completion_tokens")
        bad_kind: ErrorKind | None = None
        partial: str | None = None
        bad_reason: str | None = None
        try:
            parsed = parse(reply)
        except _Bad as bad:
            bad_kind, partial, bad.partial, bad_reason = bad.kind, bad.partial, None, bad.reason
        if bad_kind is not None:
            fail(
                bad_kind,
                "failed",
                cost,
                basis,
                provider=provider,
                prompt=prompt,
                completion=completion,
                partial=partial if keep_partial else None,
                reason=bad_reason,
            )
        seconds = time.monotonic() - started
        self._finish(
            call_id,
            slot,
            ok_key=True,
            outcome="ok",
            error_class=None,
            cost_usd=cost,
            cost_basis=basis,
            provider=provider,
            seconds=seconds,
            prompt_tokens=prompt,
            completion_tokens=completion,
        )
        return _Sent(reply, cost, basis, provider, seconds), parsed


def _chat_data(reply: dict[str, Any]) -> dict[str, Any]:
    choices = reply.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise _Bad("cut_short")
    choice = choices[0]
    message = choice.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content:
        raise _Bad("cut_short")
    if choice.get("finish_reason") != "stop":
        raise _bad_with_text("cut_short", content)
    data: Any = None
    try:
        data = _json(content)
    except _Bad:
        data = None
    if not isinstance(data, dict):
        raise _bad_with_text("not_json", content)
    return data


def _embed_vectors(reply: dict[str, Any], count: int) -> list[list[float]]:
    data = reply.get("data")
    if not isinstance(data, list) or len(data) != count:
        raise _Bad("not_json")
    ordered: list[tuple[int, list[float]]] = []
    for entry in data:
        if not isinstance(entry, dict):
            raise _Bad("not_json")
        index, vector = entry.get("index"), entry.get("embedding")
        if not isinstance(index, int) or not isinstance(vector, list):
            raise _Bad("not_json")
        if len(vector) != EMBED_DIMENSIONS:
            raise _Bad("bad_request", WRONG_SIZE)  # the provider did not honour `dimensions`
        if not all(
            isinstance(x, int | float) and not isinstance(x, bool) and math.isfinite(x)
            for x in vector
        ):
            raise _Bad("not_json")
        ordered.append((index, [float(x) for x in vector]))
    ordered.sort(key=lambda p: p[0])
    if [i for i, _ in ordered] != list(range(count)):
        raise _Bad("not_json")
    out: list[list[float]] = []
    for _, vector in ordered:
        norm = math.sqrt(math.fsum(x * x for x in vector))
        if not math.isfinite(norm) or norm == 0:
            raise _Bad("not_json")
        out.append([x / norm for x in vector])
    return out
