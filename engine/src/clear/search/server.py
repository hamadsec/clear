"""The worker's askline server (Architecture 6.2 "the one channel between api and worker", Phase 4
Task 3). Standard library only (`http.server`).

It accepts `POST /ask`, `/summary` and `/forget` only; JSON bodies of at most ASK_BODY_MAX bytes;
a token equal to the one the api wrote to ops.db at its start (re-read per request, compared
with `hmac.compare_digest`; wrong or missing: 403, counted, never logged with anything else);
and at most two requests at once (a third gets 503). Each request opens its own connections,
holdings and the index read-only and ops read-write for its `model_call` and `ask_record` rows,
and never shares the worker loop's.

Only `own` and `external` layers are accepted in a request. Nothing a request carries is
printed: errors print a fixed sentence and at most an exception's class name.
"""

import hmac
import json
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from clear.audit import AuditLog
from clear.config import Config
from clear.db import open_db
from clear.interpret.openrouter import OpenRouter, Transport
from clear.interpret.points import CHOOSE_MAX_EXCERPTS, CHOOSE_QUESTION_MAX_CHARS
from clear.interpret.settings import is_moment, load_settings
from clear.search import indexer, vectors
from clear.search.ask import (
    ALL_LAYERS,
    ASK_SOFT_DEADLINE_S,
    CATCHING_UP,
    CHANGED,
    Scope,
    SummaryResult,
    Unavailable,
    ask,
    summarise_passages,
)
from clear.search.client import ASK_BODY_MAX, ASK_PORT, TOKEN_HEADER, stored_token
from clear.stores import Store, db_path

SLOTS = 2
REQUEST_TIMEOUT_S = 10  # a client that stops sending mid-request is dropped after this
SETTINGS_UNREADABLE = "Ask is paused: the interpretation settings cannot be read"
ITEM_ID_MAX = 64


def read_token(cfg: Config) -> str:
    """The token the api wrote at its start; "" when there is none (then nothing is accepted)."""
    path = db_path(cfg, Store.OPS)
    if not path.exists():
        return ""
    ops = open_db(path, readonly=True)
    try:
        return stored_token(ops) or ""
    finally:
        ops.close()


class _Bad(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _say(text: str) -> None:
    print(text, file=sys.stderr)


class AskServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        cfg: Config,
        token_reader: Callable[[], str],
        transport: Transport | None,
        secrets: Path,
    ) -> None:
        super().__init__(address, _Handler)
        self.cfg = cfg
        self.token_reader = token_reader
        self.transport = transport
        self.secrets = secrets
        self.slots = threading.BoundedSemaphore(SLOTS)
        self.refused = 0
        self._count = threading.Lock()

    def count_refusal(self) -> int:
        with self._count:
            self.refused += 1
            return self.refused


def make_server(
    cfg: Config,
    *,
    token_reader: Callable[[], str],
    host: str = "0.0.0.0",  # noqa: S104 - inside the worker's container, on askline and egress
    port: int = ASK_PORT,
    transport: Transport | None = None,
    secrets: Path = Path("/run/secrets"),
) -> AskServer:
    return AskServer((host, port), cfg, token_reader, transport, secrets)


def serve(
    cfg: Config,
    stop: threading.Event,
    *,
    token_reader: Callable[[], str],
    host: str = "0.0.0.0",  # noqa: S104 - see make_server
    port: int = ASK_PORT,
    transport: Transport | None = None,
    secrets: Path = Path("/run/secrets"),
) -> None:
    """Serve askline until `stop` is set (the worker runs this on a daemon thread)."""
    try:
        srv = make_server(
            cfg,
            token_reader=token_reader,
            host=host,
            port=port,
            transport=transport,
            secrets=secrets,
        )
    except OSError as e:
        _say(f"The ask channel could not start ({type(e).__name__}); Ask is unavailable.")
        return
    t = threading.Thread(target=srv.serve_forever, name="clear-askline-server", daemon=True)
    t.start()
    try:
        stop.wait()
    finally:
        srv.shutdown()
        srv.server_close()


# --- what a request may say -------------------------------------------------------------------


def _scope(body: dict[str, Any]) -> Scope:
    layers = body.get("layers")
    if not isinstance(layers, list) or not all(isinstance(x, str) for x in layers):
        raise _Bad(400, "layers must be a list")
    if not set(layers) <= ALL_LAYERS:
        raise _Bad(400, "only the own and external layers may be asked")
    bounds: list[str | None] = []
    for key in ("from", "to"):
        value = body.get(key)
        if value is not None and not is_moment(value):
            raise _Bad(400, f"{key} must be a UTC time")
        bounds.append(value)
    return Scope(frozenset(layers), bounds[0], bounds[1])


def _question(body: dict[str, Any]) -> str:
    q = body.get("question")
    if not isinstance(q, str) or not 1 <= len(q) <= CHOOSE_QUESTION_MAX_CHARS:
        raise _Bad(400, "the question must be 1 to 2,000 characters")
    return q


@contextmanager
def _stores(cfg: Config) -> Iterator[tuple[sqlite3.Connection, ...]]:
    """This request's own connections: holdings and index read-only, ops and audit writable."""
    opened: list[sqlite3.Connection] = []
    try:
        holdings = open_db(db_path(cfg, Store.HOLDINGS), readonly=True)
        opened.append(holdings)
        index = open_db(db_path(cfg, Store.INDEX), readonly=True)
        opened.append(index)
        vectors.load(index)
        ops = open_db(db_path(cfg, Store.OPS))
        opened.append(ops)
        audit = open_db(db_path(cfg, Store.AUDIT))
        opened.append(audit)
        yield holdings, index, ops, audit
    finally:
        for c in opened:
            c.close()


class _Handler(BaseHTTPRequestHandler):
    server: AskServer
    timeout = REQUEST_TIMEOUT_S
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base's name
        pass  # quiet: nothing about a request is logged

    def _reply(self, status: int, data: dict[str, Any] | None = None) -> None:
        out = b"" if data is None else json.dumps(data).encode("utf-8")
        self.send_response(status)
        if data is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.send_header("Connection", "close")
        self.end_headers()
        if out:
            self.wfile.write(out)
        self.close_connection = True

    def _not_allowed(self) -> None:
        self._reply(405, {"error": "only POST is accepted"})

    do_GET = do_PUT = do_DELETE = do_PATCH = do_HEAD = _not_allowed  # noqa: N815

    def do_POST(self) -> None:  # noqa: N802 - the base's name
        started = time.monotonic()  # the api's wait began about now
        if self.path not in ("/ask", "/summary", "/forget"):
            self._reply(404, {"error": "no such path"})
            return
        expected = self.server.token_reader()
        given = self.headers.get(TOKEN_HEADER, "")
        if not expected or not hmac.compare_digest(given.encode(), expected.encode()):
            n = self.server.count_refusal()
            _say(f"The ask channel refused a request without the right token ({n} so far).")
            self._reply(403, {"error": "refused"})
            return
        kind = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if kind != "application/json":
            self._reply(415, {"error": "JSON only"})
            return
        length = self.headers.get("Content-Length", "")
        if not length.isdigit():
            self._reply(411, {"error": "a length is needed"})
            return
        if int(length) > ASK_BODY_MAX:
            self._reply(413, {"error": "too large"})
            return
        if not self.server.slots.acquire(blocking=False):
            self._reply(503, {"error": "busy"})
            return
        try:
            raw = self.rfile.read(int(length))
            try:
                body = json.loads(raw)
                if not isinstance(body, dict):
                    raise ValueError("not an object")
            except ValueError:
                self._reply(400, {"error": "not JSON"})
                return
            self._dispatch(body, started)
        except _Bad as e:
            self._reply(e.status, {"error": e.message})
        except Exception as e:
            _say(f"The ask channel could not answer ({type(e).__name__}).")
            self._reply(500, {"error": "failed"})
        finally:
            self.server.slots.release()

    def _dispatch(self, body: dict[str, Any], started: float) -> None:
        if self.path == "/forget":
            self._forget(body)
            return
        question = _question(body)
        scope = _scope(body)
        ids: list[int] = []
        if self.path == "/summary":
            raw_ids = body.get("passage_ids")
            if (
                not isinstance(raw_ids, list)
                or not 1 <= len(raw_ids) <= CHOOSE_MAX_EXCERPTS
                or not all(isinstance(i, int) and not isinstance(i, bool) for i in raw_ids)
            ):
                raise _Bad(400, "passage_ids must be 1 to 50 numbers")
            ids = raw_ids
        srv = self.server
        if not db_path(srv.cfg, Store.INDEX).exists():  # the loop has not made it yet
            if self.path == "/ask":
                self._reply(
                    200,
                    {
                        "outcome": "catching_up",
                        "reason": CATCHING_UP,
                        "tier": None,
                        "passage_ids": [],
                    },
                )
            else:
                self._unavailable(CHANGED)
            return
        with _stores(srv.cfg) as (holdings, index, ops, audit_conn):
            try:
                s = load_settings(ops)
            except RuntimeError:
                self._unavailable(SETTINGS_UNREADABLE)
                return
            or_ = OpenRouter(
                srv.cfg,
                ops,
                AuditLog(audit_conn, "worker"),
                s,
                transport=srv.transport,
                secrets=srv.secrets,
            )
            try:
                if self.path == "/ask":
                    # Set here, once per request (review M6): the api stops waiting at
                    # ASK_TIMEOUT_S, and the second tier is not sent after this.
                    deadline = started + ASK_SOFT_DEADLINE_S
                    r = ask(holdings, index, ops, or_, s, question, scope, deadline=deadline)
                    self._reply(
                        200,
                        {
                            "outcome": r.outcome,
                            "reason": r.reason,
                            "tier": r.tier,
                            "passage_ids": list(r.passage_ids),
                        },
                    )
                    return
                got = summarise_passages(holdings, index, ops, or_, s, question, ids, scope)
            finally:
                or_.close()
        if isinstance(got, Unavailable):
            self._unavailable(got.reason)
        elif isinstance(got, SummaryResult):
            self._reply(200, {"text": got.text, "withheld_reason": got.withheld_reason})

    def _unavailable(self, reason: str) -> None:
        if self.path == "/ask":
            self._reply(
                200, {"outcome": "unavailable", "reason": reason, "tier": None, "passage_ids": []}
            )
        else:
            self._reply(200, {"unavailable": reason})

    def _forget(self, body: dict[str, Any]) -> None:
        item_id = body.get("item_id")
        if not isinstance(item_id, str) or not 1 <= len(item_id) <= ITEM_ID_MAX:
            raise _Bad(400, "item_id must be an item id")
        path = db_path(self.server.cfg, Store.INDEX)
        if path.exists():
            index = open_db(path)
            try:
                vectors.load(index)
                indexer.forget(index, item_id)
            finally:
                index.close()
        self._reply(204)
