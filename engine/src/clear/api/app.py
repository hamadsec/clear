"""The FastAPI app: contract v1."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from clear import __version__
from clear.api import errors
from clear.api.errors import error_response
from clear.api.routes import router
from clear.artifacts import ArtifactStore
from clear.config import Config
from clear.db import check_filesystem, open_db
from clear.interpret.settings import ensure_embed_from, repair_interpret_from
from clear.items import SWEEP_AGE, ItemStore
from clear.migrate import migrate
from clear.runs import beat
from clear.search.client import new_token
from clear.search.words import (
    drift_past_share,
    fts_drift,
    locked_text_items,
    locked_words_rows,
    rebuild_locked_words,
)
from clear.stores import Store, artifact_root, db_path

log = logging.getLogger("clear.api")

STORES = (Store.HOLDINGS, Store.LOCKED, Store.AUDIT, Store.OPS)
_STATE_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}
SIGN_IN_BODY_CAP = 4 * 1024


def start_stores(cfg: Config) -> None:
    """Refuse unsafe folders, migrate every store, settle any interrupted retract, sweep stray
    files (pre-flight F7), repair a missing or damaged `interpret.from` (final review I2), set
    `search.embed_from` at the first start of a Clear with the search index, rebuild the
    locked words when they do not match the locked text items, and write a fresh askline token
    (Phase 4).

    The api never writes index.db: the worker creates and migrates it, and the api opens it
    read-only (its mount is read-write only because SQLite needs that to read a WAL database)."""
    for store in STORES:
        check_filesystem(db_path(cfg, store).parent)
    for store in STORES:
        conn = open_db(db_path(cfg, store))
        try:
            migrate(conn, store)
            if store in (Store.HOLDINGS, Store.LOCKED):
                items = ItemStore(conn, ArtifactStore(artifact_root(cfg, store)))
                items.recover()
                items.sweep(older_than=SWEEP_AGE, now=datetime.now(UTC))
            if store is Store.LOCKED and (
                locked_words_rows(conn) != locked_text_items(conn)
                or drift_past_share(*fts_drift(conn, "locked_words"))
            ):
                # Also when retracts left deleted rows past a fifth in bm25's totals (0.4.2):
                # 'delete-all' starts them again, here where no capture can run yet.
                rebuild_locked_words(conn)
            if store is Store.OPS and repair_interpret_from(conn, datetime.now(UTC)):
                log.warning(
                    "The moment interpretation starts from was missing or damaged. It is now "
                    "the time of this start: items recorded before it wait until queued."
                )
            if store is Store.OPS:
                ensure_embed_from(conn, datetime.now(UTC))
                new_token(conn)  # askline: a fresh token at each start (Phase 4 Task 3)
        finally:
            conn.close()


def beat_once(cfg: Config) -> None:
    conn = open_db(db_path(cfg, Store.OPS))
    try:
        beat(conn, "api", cfg.cycle_seconds, __version__)
    finally:
        conn.close()


async def _keep_beating(cfg: Config) -> None:
    while True:
        await asyncio.sleep(cfg.cycle_seconds)
        try:
            await asyncio.to_thread(beat_once, cfg)
        except Exception:
            log.exception("the api heartbeat could not be recorded")


class SameOrigin:
    """Refuse a state-changing request whose Origin names another host (no Origin: allowed)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] in _STATE_CHANGING:
            headers = Headers(scope=scope)
            origin = headers.get("origin")
            if origin is not None:
                host = headers.get("host", "").lower()
                if urlsplit(origin).netloc.lower() != host:
                    response = error_response(
                        403,
                        "cross_site_request",
                        "This request came from another site, so it was refused.",
                    )
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)


class SignInBodyCap:
    """Read at most SIGN_IN_BODY_CAP bytes of a sign-in body; more is refused unread (413)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not (
            scope["type"] == "http" and scope["method"] == "POST" and scope["path"] == "/v1/session"
        ):
            await self.app(scope, receive, send)
            return
        too_large = error_response(
            413, "too_large", "The sign-in request is too large; send only the passphrase."
        )
        declared = Headers(scope=scope).get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > SIGN_IN_BODY_CAP:
            await too_large(scope, receive, send)
            return
        held: list[Message] = []
        size = 0
        while True:
            message = await receive()
            held.append(message)
            if message["type"] != "http.request":
                break
            size += len(message.get("body", b""))
            if size > SIGN_IN_BODY_CAP:
                await too_large(scope, receive, send)
                return
            if not message.get("more_body", False):
                break

        async def replay() -> Message:
            return held.pop(0) if held else await receive()

        await self.app(scope, replay, send)


async def _internal_error(request: Request, exc: Exception) -> JSONResponse:
    return error_response(500, "internal_error", "Something went wrong inside Clear.")


def create_app(cfg: Config) -> FastAPI:
    """Build the app. Stores are opened and migrated only when it starts (its lifespan)."""

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await asyncio.to_thread(start_stores, cfg)
        await asyncio.to_thread(beat_once, cfg)
        beating = asyncio.create_task(_keep_beating(cfg))
        try:
            yield
        finally:
            beating.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beating

    app = FastAPI(
        title="Clear",
        version="1.0",
        summary="Contract v1 of Clear, a single-user, self-hosted second brain.",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.cfg = cfg
    app.include_router(router)
    errors.install(app)
    app.add_exception_handler(Exception, _internal_error)
    app.add_middleware(SignInBodyCap)
    app.add_middleware(SameOrigin)  # added last, so it runs first
    return app
