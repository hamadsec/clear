"""Contract v1 routes: thin HTTP wrappers over capture, items, runs and auth.

Each request gets its own SQLite connections and its own worker thread: every database and
file call of the request runs on that one thread, so no connection ever crosses threads, and
the event loop is never blocked by disk or by a waiting write lock.
"""

import asyncio
import json
import sqlite3
import unicodedata
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any, Literal, cast
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, Path, Query, Request, Response
from fastapi.responses import FileResponse
from starlette.requests import ClientDisconnect

from clear import __version__
from clear.actions import store as actions
from clear.actions.gate import gate_status
from clear.api.errors import (
    NOT_SET_UP_MESSAGE,
    ApiError,
    invalid_settings,
    locked_item,
    not_applied,
    not_found,
    not_signed_in,
    settings_unreadable,
    storage_unavailable,
)
from clear.api.form import read_capture_form
from clear.api.schemas import (
    ActionKind,
    ActionOut,
    ActionPage,
    AskIn,
    AskOut,
    CalendarDay,
    CalendarOut,
    CaptureOut,
    ChangeSummary,
    DecisionIn,
    EntityList,
    EntityMention,
    EntityOut,
    EntityView,
    ErrorBody,
    Health,
    HelpRouteOut,
    HelpRouteState,
    ImportList,
    ImportOut,
    ImportWithReport,
    Interpretation,
    InterpretationOverview,
    InterpretSettingsIn,
    InterpretSettingsOut,
    ItemActions,
    ItemOut,
    ItemPage,
    ItemWithText,
    LastRun,
    Meta,
    ProposalReverted,
    PushEndpoint,
    PushKey,
    PushSubscriptionIn,
    Queued,
    QueueIn,
    Quote,
    Reinterpreting,
    ReminderSettings,
    Reverted,
    RunOut,
    RunResult,
    Runs,
    SearchKind,
    SearchMatch,
    SearchResults,
    ServiceOut,
    SessionInfo,
    SignIn,
    Status,
    SummaryIn,
    SummaryOut,
    TodayOut,
)
from clear.artifacts import ArtifactDamaged, ArtifactMissing, ArtifactStore, TooLarge
from clear.audit import AuditLog
from clear.auth import (
    NotSetUp,
    TooManyAttempts,
    WrongPassphrase,
    is_set_up,
    resolve_session,
    session_expires_at,
    sign_in,
    sign_out,
)
from clear.capture import (
    InvalidCapture,
    UnsupportedType,
    item_display,
    list_items,
    max_upload_bytes,
    note_pictures,
    read_item,
    read_original,
    record_capture,
    retract,
    shows_help_route,
)
from clear.config import Config
from clear.db import open_db
from clear.help.route import contacts_state, help_route, mark_seen, pending_risk
from clear.imports.revert import (
    ImportRunning,
    NoSuchImport,
    RevertRefused,
    batch_state,
    revert_batch,
)
from clear.interpret import overview
from clear.interpret.apply import current_facts, revert_proposal
from clear.interpret.queue import (
    queue_failed,
    queue_for_actions,
    queue_held,
    reinterpret,
    try_waiting_now,
)
from clear.interpret.settings import InterpretSettings, load_settings, save_settings
from clear.interpret.spend import month_spent
from clear.items import Item, ItemStore, Kind, kinds_of
from clear.layers import Actor
from clear.remind import daily, push
from clear.remind import settings as reminder
from clear.runs import last_run, runs_on_day, status
from clear.search import entities
from clear.search.ask import CHANGED, NO_LAYER, Scope, Unavailable
from clear.search.client import NO_TOKEN, ask_worker, forget_worker, stored_token, summarise_worker
from clear.search.indexer import CATCHING_UP_WORDS, index_status
from clear.search.passages import base_version, checked, passage_refs
from clear.search.words import INDEXED_LAYERS, fold, query_tokens, search_index, search_locked
from clear.stores import Store, artifact_root, db_path
from clear.tidy import Display

CONTRACT = "1.0"
COOKIE = "clear_session"
AUDIT_SERVICE = "api"
ANONYMOUS = "anonymous"


class RequestDb:
    """One request's connections, opened lazily on the request's own worker thread."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="clear-request")
        self._conns: dict[Store, sqlite3.Connection] = {}

    async def run[T](self, fn: Callable[[], T]) -> T:
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn)

    # The methods below are called only inside `run`.
    def conn(self, store: Store) -> sqlite3.Connection:
        if store is Store.INDEX:
            raise ValueError("the api opens the index read-only only: use index()")
        if store not in self._conns:
            self._conns[store] = open_db(db_path(self.cfg, store))
        return self._conns[store]

    def index(self) -> sqlite3.Connection | None:
        """index.db, read-only and query-only: the api never writes it (Phase 4); its mount is
        read-write only because SQLite needs that to read a WAL database. None until the worker
        has made it."""
        if Store.INDEX not in self._conns:
            path = db_path(self.cfg, Store.INDEX)
            if not path.exists():
                return None
            conn = open_db(path, readonly=True)
            conn.execute("PRAGMA query_only = ON")
            self._conns[Store.INDEX] = conn
        return self._conns[Store.INDEX]

    def item_stores(self) -> dict[Store, ItemStore]:
        # Recovery ran once at start; a per-request store must not run it (see ItemStore).
        return {
            s: ItemStore(self.conn(s), ArtifactStore(artifact_root(self.cfg, s)), recover=False)
            for s in (Store.HOLDINGS, Store.LOCKED)
        }

    def audit(self) -> AuditLog:
        return AuditLog(self.conn(Store.AUDIT), AUDIT_SERVICE)

    def _close(self) -> None:
        for c in self._conns.values():
            c.close()
        self._conns.clear()

    async def release(self) -> None:
        """Close every connection now; a later call opens them again. Ask calls this before
        it waits for the worker, so no connection is held meanwhile (Review Focus 3)."""
        await self.run(self._close)

    async def aclose(self) -> None:
        try:
            await self.run(self._close)
        finally:
            self._executor.shutdown(wait=False)


def _own(stores: dict[Store, ItemStore], item: Item) -> sqlite3.Connection:
    return stores[Store.LOCKED if item.layer == "locked" else Store.HOLDINGS].conn


def _display(stores: dict[Store, ItemStore], item: Item) -> Display:
    return item_display(_own(stores, item), item)


def _now() -> datetime:
    """The api's clock for local days (Today, late, the calendar); tests set it."""
    return datetime.now(UTC)


def _cfg(request: Request) -> Config:
    cfg: Config = request.app.state.cfg
    return cfg


async def get_db(request: Request) -> AsyncIterator[RequestDb]:
    db = RequestDb(_cfg(request))
    try:
        yield db
    finally:
        await db.aclose()


Db = Annotated[RequestDb, Depends(get_db)]


async def get_owner(request: Request, db: Db) -> Actor:
    token = request.cookies.get(COOKIE)
    if not token:
        raise not_signed_in()
    actor = await db.run(lambda: resolve_session(db.conn(Store.OPS), token, datetime.now(UTC)))
    if actor is None:
        raise not_signed_in()
    return actor


Owner = Annotated[Actor, Depends(get_owner)]


# An original is shown, never run: no script, sandboxed, and the browser may not guess its type.
ORIGINAL_CSP = "sandbox; default-src 'none'; img-src 'self' data:; media-src 'self'"


def _disposition(media_type: str) -> str:
    """Photos and voice notes open in place; anything that could carry script is downloaded."""
    main = media_type.split(";", 1)[0].strip().lower()
    if main == "image/svg+xml":
        return "attachment"
    if main.startswith(("image/", "audio/", "text/plain")):
        return "inline"
    return "attachment"


def _cookie(token: str, *, max_age: int) -> str:
    # Written out, so the attributes read exactly as the contract states them.
    return f"{COOKIE}={token}; HttpOnly; Max-Age={max_age}; Path=/; SameSite=Strict; Secure"


def _errors(*codes: int) -> dict[int | str, dict[str, Any]]:
    return {c: {"model": ErrorBody} for c in (401, *codes)}


router = APIRouter(prefix="/v1")


@router.get("/health", response_model=Health)
async def health(db: Db) -> Health:
    def check() -> None:
        for s in (Store.HOLDINGS, Store.LOCKED, Store.AUDIT, Store.OPS):
            db.conn(s).execute("SELECT 1").fetchone()

    await db.run(check)
    return Health(ok=True)


@router.get("/meta", response_model=Meta)
async def meta(request: Request) -> Meta:
    return Meta(contract=CONTRACT, engine=__version__, timezone=_cfg(request).timezone)


@router.post(
    "/session",
    status_code=204,
    response_class=Response,
    responses={c: {"model": ErrorBody} for c in (401, 422, 429, 503)},
)
async def start_session(body: SignIn, request: Request, db: Db) -> Response:
    cfg = _cfg(request)

    def work() -> str:
        ops = db.conn(Store.OPS)
        if not is_set_up(ops):
            raise NotSetUp("no passphrase has been set")
        audit = db.audit()
        try:
            token = sign_in(ops, body.passphrase, datetime.now(UTC), session_days=cfg.session_days)
        except WrongPassphrase:
            audit.append(actor=ANONYMOUS, purpose="sign-in", op="session.fail")
            raise
        audit.append(actor="owner", purpose="sign-in", op="session.start")
        return token

    try:
        token = await db.run(work)
    except NotSetUp:
        raise ApiError(503, "not_set_up", NOT_SET_UP_MESSAGE) from None
    except WrongPassphrase:
        raise ApiError(401, "wrong_passphrase", "That passphrase is not right.") from None
    except TooManyAttempts as e:
        raise ApiError(
            429,
            "too_many_attempts",
            f"Too many wrong passphrases. Try again in {e.retry_after_seconds} seconds.",
            headers={"Retry-After": str(e.retry_after_seconds)},
        ) from None
    response = Response(status_code=204)
    response.headers.append("set-cookie", _cookie(token, max_age=cfg.session_days * 86400))
    return response


@router.get("/session", response_model=SessionInfo, responses=_errors())
async def get_session(request: Request, db: Db, actor: Owner) -> SessionInfo:
    token = request.cookies.get(COOKIE, "")
    expires = await db.run(lambda: session_expires_at(db.conn(Store.OPS), token))
    if expires is None:
        raise not_signed_in()
    return SessionInfo(actor="owner", expires_at=expires)


@router.delete("/session", status_code=204, response_class=Response, responses=_errors(403))
async def end_session(request: Request, db: Db, actor: Owner) -> Response:
    token = request.cookies.get(COOKIE, "")

    def work() -> None:
        db.audit().append(actor=actor.name, purpose="sign-in", op="session.end")
        sign_out(db.conn(Store.OPS), token)

    await db.run(work)
    response = Response(status_code=204)
    response.headers.append("set-cookie", _cookie("", max_age=0))
    return response


_TRUE = {"true", "1", "on", "yes"}
_FALSE = {"false", "0", "off", "no"}


def _locked(value: str | None) -> bool:
    if value is None:
        return False
    v = value.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    raise InvalidCapture("locked must be true or false.")


def _captured_at(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value.strip())
    except ValueError:
        raise InvalidCapture(
            "captured_at must be an ISO-8601 time with a time zone, for example "
            "2027-01-01T09:00:00Z."
        ) from None


_CAPTURE_BODY: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "description": (
                        "Exactly one of text or file. Send the other fields before the file."
                    ),
                    "properties": {
                        "text": {"type": "string"},
                        "locked": {"type": "boolean", "default": False},
                        "captured_at": {"type": "string", "format": "date-time"},
                        "client_capture_id": {"type": "string", "maxLength": 64},
                        "file": {"type": "string", "format": "binary"},
                    },
                }
            },
            "application/x-www-form-urlencoded": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "locked": {"type": "boolean", "default": False},
                        "captured_at": {"type": "string", "format": "date-time"},
                        "client_capture_id": {"type": "string", "maxLength": 64},
                    },
                    "required": ["text"],
                }
            },
        },
    }
}


@router.post(
    "/captures",
    status_code=201,
    response_model=CaptureOut,
    responses={
        200: {"model": CaptureOut, "description": "Already stored under this client_capture_id"},
        **_errors(403, 413, 415, 422, 503),
    },
    openapi_extra=_CAPTURE_BODY,
)
async def create_capture(request: Request, response: Response, db: Db, actor: Owner) -> CaptureOut:
    cfg = _cfg(request)
    loop = asyncio.get_running_loop()
    body = request.stream()

    async def next_chunk() -> bytes:
        return await anext(body, b"")

    def pull() -> bytes:
        # Called on the request's worker thread: fetch the next piece from the event loop.
        return asyncio.run_coroutine_threadsafe(next_chunk(), loop).result()

    def work() -> tuple[Item, bool, HelpRouteOut | None, Display]:
        form = read_capture_form(
            request.headers.get("content-type"), pull, text_cap=max_upload_bytes(cfg)
        )
        f = form.fields
        stores = db.item_stores()
        item, created = record_capture(
            stores,
            db.audit(),
            cfg,
            actor=actor,
            text=f.get("text"),
            file=form.file,  # type: ignore[arg-type]  # a readable stream: read(size)
            media_type=form.file_media_type,
            locked=_locked(f.get("locked")),
            captured_at=_captured_at(f.get("captured_at")),
            client_capture_id=f.get("client_capture_id"),
        )
        # FR-16.8: the route goes with the answer, so the page shows it before "Saved".
        route = None
        if shows_help_route(stores, item):
            route = HelpRouteOut.of(help_route(db.conn(Store.OPS)))
        return item, created, route, _display(stores, item)

    try:
        item, created, route, shown = await db.run(work)
    except InvalidCapture as e:
        raise ApiError(422, "invalid_capture", str(e)) from None
    except UnsupportedType as e:
        raise ApiError(415, "unsupported_type", str(e)) from None
    except TooLarge:
        raise ApiError(
            413,
            "too_large",
            f"This is over the {cfg.max_upload_mb} MB limit. Nothing was kept.",
        ) from None
    except ClientDisconnect:
        raise ApiError(
            422, "invalid_capture", "The upload was cut off. Nothing was kept."
        ) from None
    except ArtifactMissing, OSError, sqlite3.OperationalError:
        # ArtifactMissing here means a parallel retract took the file: send it again.
        raise storage_unavailable() from None
    if not created:
        response.status_code = 200
    return CaptureOut(**ItemOut.of(item, shown).model_dump(), help_route=route)


@router.get("/items", response_model=ItemPage, responses=_errors(422))
async def get_items(
    db: Db,
    actor: Owner,
    before: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    kind: Kind | None = None,
) -> ItemPage:
    """Newest first. With `kind`, only that kind, and `hidden` says how many others there are
    (FR-20.13)."""

    def work() -> ItemPage:
        stores = db.item_stores()
        items, next_before, hidden = list_items(
            stores, db.audit(), actor=actor, before=before, limit=limit, kind=kind
        )
        return ItemPage(
            items=[ItemOut.of(i, _display(stores, i)) for i in items],
            next_before=next_before,
            hidden=hidden,
        )

    return await db.run(work)


@router.get("/items/{item_id}", response_model=ItemWithText, responses=_errors(404))
async def get_item(item_id: str, db: Db, actor: Owner) -> ItemWithText:
    def work() -> ItemWithText | None:
        stores = db.item_stores()
        item = read_item(stores, db.audit(), actor=actor, item_id=item_id)
        if item is None:
            return None
        return ItemWithText.with_text(
            item, _display(stores, item), note_pictures(_own(stores, item), item)
        )

    got = await db.run(work)
    if got is None:
        raise not_found()
    return got


@router.get(
    "/items/{item_id}/original",
    response_class=Response,
    responses={
        200: {
            "description": "The original bytes, with the stored media type; ETag is the digest",
            "content": {"application/octet-stream": {"schema": {"type": "string"}}},
        },
        **_errors(404, 500),
    },
)
async def get_original(item_id: str, db: Db, actor: Owner) -> Response:
    try:
        original = await db.run(
            lambda: read_original(db.item_stores(), db.audit(), actor=actor, item_id=item_id)
        )
    except ArtifactMissing:
        raise ApiError(
            500, "artifact_missing", "The file behind this item is gone. It cannot be served."
        ) from None
    except ArtifactDamaged:
        raise ApiError(
            500,
            "artifact_damaged",
            "The file behind this item no longer matches its fingerprint. It is not served.",
        ) from None
    if original is None:
        raise not_found()
    headers = {
        "ETag": f'"{original.etag}"',
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": ORIGINAL_CSP,
        "Content-Disposition": _disposition(original.media_type),
    }
    if original.path is not None:
        return FileResponse(original.path, media_type=original.media_type, headers=headers)
    return Response(original.data, media_type=original.media_type, headers=headers)


@router.delete(
    "/items/{item_id}", status_code=204, response_class=Response, responses=_errors(403, 404)
)
async def delete_item(
    item_id: str, request: Request, db: Db, actor: Owner, background: BackgroundTasks
) -> Response:
    def work() -> tuple[bool, str | None]:
        stores = db.item_stores()
        # Only an item of holdings is named to the worker; a locked id never leaves the api.
        in_holdings = stores[Store.HOLDINGS].get(item_id) is not None
        done = retract(stores, db.audit(), actor=actor, item_id=item_id)
        token = stored_token(db.conn(Store.OPS)) if done and in_holdings else None
        return done, token

    done, token = await db.run(work)
    if not done:
        raise not_found()
    if token is not None:
        # After the answer, best effort: every read path re-checks base meanwhile, and the
        # worker's daily check removes it anyway (Phase 4 Task 3).
        background.add_task(forget_worker, _cfg(request), token, item_id)
    return Response(status_code=204)


def _result(row: sqlite3.Row) -> RunResult:
    """A run that has not finished is reported as such, never as ok."""
    if row["finished_at"] is None:
        return "unfinished"
    return cast(RunResult, row["result"])


def _last(row: sqlite3.Row | None) -> LastRun | None:
    if row is None:
        return None
    return LastRun(
        started_at=row["started_at"], finished_at=row["finished_at"], result=_result(row)
    )


@router.get("/status", response_model=Status, responses=_errors())
async def get_status(db: Db, actor: Owner) -> Status:
    def work() -> Status:
        ops = db.conn(Store.OPS)
        return Status(
            services=[
                ServiceOut(
                    service=s.service, state=s.state, last_beat=s.last_beat, version=s.version
                )
                for s in status(ops, datetime.now(UTC))
            ],
            last_backup=_last(last_run(ops, "backup", "backup")),
            last_restore_drill=_last(last_run(ops, "backup", "restore_drill")),
            interrupted_import=_interrupted_import(db.conn(Store.HOLDINGS)),
            help_contacts=contacts_state(ops),
            interpretation=overview.status_line(db.conn(Store.HOLDINGS), ops),
            search=_search_line(db),
            actions=_GATE_LINES[gate_status(db.conn(Store.HOLDINGS), ops)],
            reminders=reminder.status_line(ops),
        )

    return await db.run(work)


@router.get("/help-route", response_model=HelpRouteState, responses=_errors())
async def get_help_route(db: Db, actor: Owner) -> HelpRouteState:
    """FR-16.8: a sign of risk from interpretation (or a capture whose route was not yet
    dismissed) shows the route the next time the page opens, before anything else."""

    def work() -> HelpRouteState:
        show = pending_risk(db.conn(Store.HOLDINGS), db.conn(Store.LOCKED))
        route = help_route(db.conn(Store.OPS))
        return HelpRouteState(show=show, route=HelpRouteOut.of(route) if route else None)

    return await db.run(work)


@router.post("/help-route/seen", status_code=204, response_class=Response, responses=_errors(403))
async def help_route_seen(db: Db, actor: Owner) -> Response:
    await db.run(lambda: mark_seen(db.conn(Store.HOLDINGS), db.conn(Store.LOCKED)))
    return Response(status_code=204)


def _interrupted_import(conn: sqlite3.Connection) -> str | None:
    now = datetime.now(UTC)
    rows = conn.execute(
        "SELECT * FROM import_batch WHERE status IN ('running', 'verifying', 'reverting') "
        "ORDER BY started_at DESC, id DESC"
    ).fetchall()
    return next((r["id"] for r in rows if batch_state(r, now) == "interrupted"), None)


@router.get("/runs", response_model=Runs, responses=_errors(422))
async def get_runs(request: Request, day: date, db: Db, actor: Owner) -> Runs:
    tz = _cfg(request).timezone

    def work() -> Runs:
        rows = runs_on_day(db.conn(Store.OPS), day, tz)
        return Runs(
            runs=[
                RunOut(
                    id=r["id"],
                    service=r["service"],
                    kind=r["kind"],
                    started_at=r["started_at"],
                    finished_at=r["finished_at"],
                    result=_result(r),
                    detail=json.loads(r["detail"]) if r["detail"] else None,
                    cost_usd=r["cost_usd"],
                )
                for r in rows
            ]
        )

    return await db.run(work)


@router.get("/imports", response_model=ImportList, responses=_errors())
async def get_imports(db: Db, actor: Owner) -> ImportList:
    def work() -> ImportList:
        rows = db.conn(Store.HOLDINGS).execute(
            "SELECT * FROM import_batch ORDER BY started_at DESC, id DESC"
        )
        now = datetime.now(UTC)
        out = ImportList(imports=[ImportOut.of(r, now) for r in rows.fetchall()])
        db.audit().append(actor=actor.name, purpose="view", op="import.list")
        return out

    return await db.run(work)


@router.get("/imports/{import_id}", response_model=ImportWithReport, responses=_errors(404))
async def get_import(import_id: str, db: Db, actor: Owner) -> ImportWithReport:
    def work() -> ImportWithReport | None:
        row = (
            db.conn(Store.HOLDINGS)
            .execute("SELECT * FROM import_batch WHERE id = ?", (import_id,))
            .fetchone()
        )
        if row is None:
            return None
        db.audit().append(actor=actor.name, purpose="view", op="import.read")
        base = ImportOut.of(row, datetime.now(UTC))
        return ImportWithReport(**base.model_dump(), report=row["report"])

    found = await db.run(work)
    if found is None:
        raise not_found()
    return found


@router.delete("/imports/{import_id}", response_model=Reverted, responses=_errors(404, 409, 503))
async def delete_import(import_id: str, db: Db, actor: Owner) -> Reverted:
    # On the request's own worker thread and connections, so the event loop stays free; the
    # revert commits in chunks under the write lock, so a capture waits for one chunk at most.
    def work() -> Reverted:
        summary = revert_batch(
            db.conn(Store.HOLDINGS),
            ArtifactStore(artifact_root(db.cfg, Store.HOLDINGS)),
            db.audit(),
            batch_id=import_id,
            actor=actor,
            now=datetime.now(UTC),
        )
        return Reverted(
            items_removed=summary.items_removed, artifacts_removed=summary.artifacts_removed
        )

    try:
        return await db.run(work)
    except NoSuchImport:
        raise not_found() from None
    except ImportRunning as e:
        raise ApiError(409, "import_running", str(e)) from None
    except RevertRefused as e:
        raise ApiError(409, "revert_refused", str(e)) from None


# --- interpretation (Phase 3) ----------------------------------------------------------------
# The api reads what the worker wrote and records the owner's choices; it never calls a model.
# Each route's audit line is written before the work it records (an attempt), except a revert,
# whose line revert_proposal writes itself (carry 2).


def _settings(ops: sqlite3.Connection) -> InterpretSettings:
    try:
        return load_settings(ops)
    except RuntimeError:  # interpret.from missing or damaged: the api's next start repairs it
        raise settings_unreadable() from None


@router.get(
    "/items/{item_id}/interpretation", response_model=Interpretation, responses=_errors(404)
)
async def get_interpretation(item_id: str, db: Db, actor: Owner) -> Interpretation:
    def work() -> dict[str, Any] | None:
        stores = db.item_stores()
        if stores[Store.LOCKED].get(item_id) is not None:
            db.audit().append(
                actor=actor.name, purpose="view", op="interpret.read", item_id=item_id
            )
            return overview.locked_view(item_id)
        if stores[Store.HOLDINGS].get(item_id) is None:
            return None
        db.audit().append(actor=actor.name, purpose="view", op="interpret.read", item_id=item_id)
        holdings = db.conn(Store.HOLDINGS)
        found = overview.item_interpretation(holdings, item_id)
        index = db.index()
        if found is not None and index is not None:
            groups = entities.entities_of_item(index, holdings, item_id)
            for f in found["facts"]:
                f["entity_id"] = groups.get(f["id"])
        return found

    found = await db.run(work)
    if found is None:
        raise not_found()
    return Interpretation.model_validate(found)


@router.post(
    "/items/{item_id}/reinterpret",
    status_code=202,
    response_model=Reinterpreting,
    responses=_errors(403, 404, 409),
)
async def post_reinterpret(item_id: str, db: Db, actor: Owner) -> Reinterpreting:
    """FR-3.5, FR-19.9: read and derive the item again from its kept original. The current
    interpretation stays until the new one applies; a rejected new one leaves it in place."""

    def work() -> bool:
        stores = db.item_stores()
        if stores[Store.LOCKED].get(item_id) is not None:
            # A refused attempt is an attempt all the same (Task 9 M4).
            db.audit().append(
                actor=actor.name, purpose="owner", op="interpret.queue", item_id=item_id
            )
            raise locked_item()
        if stores[Store.HOLDINGS].get(item_id) is None:
            return False
        db.audit().append(actor=actor.name, purpose="owner", op="interpret.queue", item_id=item_id)
        return reinterpret(db.conn(Store.HOLDINGS), item_id)

    if not await db.run(work):
        raise not_found()
    return Reinterpreting(item_id=item_id, state="waiting")


@router.delete(
    "/proposals/{proposal_id}", response_model=ProposalReverted, responses=_errors(403, 404, 409)
)
async def delete_proposal(proposal_id: str, db: Db, actor: Owner) -> ProposalReverted:
    """CON-5.13: undo one interpretation as a unit, bringing back what it replaced. Undoing one
    already undone changes nothing (facts_removed 0)."""

    def work() -> int:
        holdings = db.conn(Store.HOLDINGS)
        undone = revert_proposal(holdings, db.audit(), proposal_id, actor=actor.name)
        if undone is not None:
            return undone.facts_removed
        status = overview.proposal_status(holdings, proposal_id)
        if status is None:
            raise not_found()
        if status != "reverted":
            raise not_applied()
        return 0

    return ProposalReverted(facts_removed=await db.run(work))


@router.post("/interpretation/queue", response_model=Queued, responses=_errors(403, 422))
async def post_queue(body: QueueIn, db: Db, actor: Owner) -> Queued:
    """Owner decision D4: the held backlog is read only when queued, all or by import batch.
    `failed` (0.3.5) queues the items that failed or were rejected, to be read again.
    `actions` (Phase 5, D1) queues the items with a promise or a date to be derived again from
    what they hold, so their next actions are proposed; nothing is read again."""
    if [body.all, body.batch_id is not None, body.failed, body.actions].count(True) != 1:
        raise ApiError(
            422,
            "invalid_request",
            'Queue exactly one of: every held item ({"all": true}), one import batch '
            '("batch_id"), the failed and rejected items ({"failed": true}), or the items '
            'whose next actions are not proposed yet ({"actions": true}).',
        )

    def work() -> int:
        db.audit().append(actor=actor.name, purpose="owner", op="interpret.queue")
        if body.failed:
            return queue_failed(db.conn(Store.HOLDINGS), load_settings(db.conn(Store.OPS)))
        if body.actions:
            return queue_for_actions(db.conn(Store.HOLDINGS), load_settings(db.conn(Store.OPS)))
        return queue_held(db.conn(Store.HOLDINGS), batch_id=body.batch_id, all_held=body.all)

    return Queued(queued=await db.run(work))


@router.get("/interpretation", response_model=InterpretationOverview, responses=_errors(503))
async def get_interpretation_overview(
    request: Request, db: Db, actor: Owner
) -> InterpretationOverview:
    tz = _cfg(request).timezone

    def work() -> InterpretationOverview:
        ops, holdings = db.conn(Store.OPS), db.conn(Store.HOLDINGS)
        db.audit().append(actor=actor.name, purpose="view", op="interpret.read")
        s = _settings(ops)
        _, worker_problems = overview.worker_report(ops)
        return InterpretationOverview.model_validate(
            {
                "status": overview.status_line(holdings, ops),
                "counts": overview.state_counts(holdings),
                "month_spent_usd": round(month_spent(ops, tz=tz, now=datetime.now(UTC)), 6),
                "cap_usd": s.cap_usd,
                "enabled": any(p.enabled for p in s.points.values()),
                "points": overview.points_view(s),
                "key_slots": overview.key_slots(ops),
                "last_error_kind": overview.last_error_kind(ops),
                "problems": list(dict.fromkeys([*s.damaged, *worker_problems])),
            }
        )

    return await db.run(work)


@router.get("/settings/interpretation", response_model=InterpretSettingsOut, responses=_errors(503))
async def get_interpret_settings(db: Db, actor: Owner) -> InterpretSettingsOut:
    def work() -> InterpretSettingsOut:
        db.audit().append(actor=actor.name, purpose="view", op="interpret.read")
        return InterpretSettingsOut.of(_settings(db.conn(Store.OPS)))

    return await db.run(work)


@router.put(
    "/settings/interpretation",
    response_model=InterpretSettingsOut,
    responses=_errors(403, 422, 503),
)
async def put_interpret_settings(
    body: InterpretSettingsIn, db: Db, actor: Owner
) -> InterpretSettingsOut:
    """Every setting at once, checked by save_settings: a refusal changes nothing. Saving
    repairs a damaged stored setting, and lets every waiting item be tried at once. Facts
    already derived stay as they are (FR-19.9): reinterpreting is the owner's choice."""

    def work() -> InterpretSettingsOut:
        ops = db.conn(Store.OPS)
        db.audit().append(actor=actor.name, purpose="owner", op="settings.change")
        s = body.to_settings(_settings(ops).interpret_from)
        try:
            save_settings(ops, s)
        except ValueError as e:
            raise invalid_settings(str(e)) from None
        try_waiting_now(db.conn(Store.HOLDINGS))
        return InterpretSettingsOut.of(_settings(ops))

    return await db.run(work)


def _moment(value: str | None, name: str) -> datetime | None:
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        moment = None
    if moment is None or moment.tzinfo is None:
        raise ApiError(
            422,
            "invalid_request",
            f"{name} must be an ISO-8601 time with a time zone, for example 2027-01-01T00:00:00Z.",
        )
    return moment


@router.get("/changes/summary", response_model=ChangeSummary, responses=_errors(422))
async def get_changes_summary(
    db: Db,
    actor: Owner,
    start: Annotated[str | None, Query(alias="from", max_length=64)] = None,
    end: Annotated[str | None, Query(alias="to", max_length=64)] = None,
) -> ChangeSummary:
    """CON-5.14: how many changes to the holdings in [from, to) were made by code and how many
    by judgement. Either end may be left open."""
    since, until = _moment(start, "from"), _moment(end, "to")

    def work() -> ChangeSummary:
        db.audit().append(actor=actor.name, purpose="view", op="interpret.read")
        return ChangeSummary.model_validate(
            overview.changes_summary(db.conn(Store.HOLDINGS), since, until)
        )

    return await db.run(work)


# --- search and Ask (Phase 4) --------------------------------------------------------------------
# Word search is the api's own: index.db read-only, the locked words in locked.db, every hit
# re-checked against base and its excerpt cut from base (FR-13.3). Ask goes to the worker over
# askline with the question, the permitted layers and the period only; the api cuts the quotes
# from base itself. Neither a question nor a search's words are stored or logged.

NO_WORDS = "Type at least one word to search for."
EXCERPT_CHARS = 240
_LEAD = 60  # characters shown before the first word found
_SEARCH_LINES = {
    "up_to_date": "words and meaning",
    "catching_up": "catching up",
    "meaning_held": "meaning entries waiting for your yes",
}


def _search_line(db: RequestDb) -> str:
    """The state of search for GET /v1/status, in plain words."""
    index = db.index()
    if index is None:
        return "catching up"
    try:
        model: str | None = load_settings(db.conn(Store.OPS)).points["embed"].model
    except RuntimeError:
        model = None
    st = index_status(index, db.conn(Store.HOLDINGS), embed_model=model)
    return _SEARCH_LINES.get(st.state) or f"words only: {st.reason}"


def _period(start: date | None, end: date | None, tz: str) -> tuple[str | None, str | None]:
    """[first day 00:00, the day after the last 00:00) in the owner's time zone, as UTC stamps."""
    if start is not None and end is not None and end < start:
        raise ApiError(422, "invalid_request", "The period ends before it starts.")
    zone = ZoneInfo(tz)

    def at(day: date) -> str:
        moment = datetime.combine(day, time(0), tzinfo=zone).astimezone(UTC)
        return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    return (
        None if start is None else at(start),
        None if end is None else at(end + timedelta(days=1)),
    )


def _shown(item: Item, kind: str | None, since: str | None, until: str | None) -> bool:
    if kind is not None and kind not in kinds_of(item):
        return False
    if since is not None and item.captured_at < since:
        return False
    return until is None or item.captured_at < until


def _found(word: str, toks: list[str]) -> bool:
    w = fold(word)
    return any(w == t or (len(t) >= 3 and t in w) for t in toks)


def _excerpt(text: str, toks: list[str]) -> tuple[str, list[tuple[int, int]]]:
    """At most EXCERPT_CHARS of `text` around the first word found, and where the words are."""
    words: list[tuple[int, int]] = []
    begin: int | None = None
    for i, ch in enumerate(text):
        inside = unicodedata.category(ch)[0] in "LNM"
        if inside and begin is None:
            begin = i
        elif not inside and begin is not None:
            words.append((begin, i))
            begin = None
    if begin is not None:
        words.append((begin, len(text)))
    hits = [(a, b) for a, b in words if _found(text[a:b], toks)]
    first = hits[0][0] if hits else 0
    lo = max(0, first - _LEAD)
    hi = min(len(text), lo + EXCERPT_CHARS)
    spans = [(a - lo, b - lo) for a, b in hits if a >= lo and b <= hi]
    return text[lo:hi], spans


def _match(
    stores: dict[Store, ItemStore],
    item: Item,
    source: str,
    reading_kind: str | None,
    text: str,
    toks: list[str],
) -> SearchMatch:
    excerpt, spans = _excerpt(text, toks)
    return SearchMatch(
        item=ItemOut.of(item, _display(stores, item)),
        source=cast(Any, source),
        reading_kind=reading_kind,
        derived=source != "original",
        excerpt=excerpt,
        highlights=spans,
    )


def _fact_hit(
    holdings: sqlite3.Connection, index: sqlite3.Connection, entry_id: int
) -> tuple[Item, str] | None:
    """A fact hit as base holds it now: its item, current and unchanged, and the fact's words."""
    row = index.execute(
        "SELECT item_id, fact_id, layer, base_version FROM fact_entry WHERE id = ?", (entry_id,)
    ).fetchone()
    if row is None:
        return None
    item = ItemStore(holdings, cast(ArtifactStore, None)).get(row[0])
    if item is None or item.layer != row[2] or item.layer not in INDEXED_LAYERS:
        return None
    if base_version(holdings, item) != row[3]:
        return None
    for f in current_facts(holdings, item.id):
        if f["id"] == row[1]:
            return item, str(f["value"])
    return None


@router.get("/search", response_model=SearchResults, responses=_errors(422))
async def get_search(
    request: Request,
    db: Db,
    actor: Owner,
    q: Annotated[str, Query(min_length=1, max_length=10_000)],
    kind: SearchKind | None = None,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> SearchResults:
    """Word search (NFR-1.3): needs no worker and no key. Locked items come in their own group,
    found by their words only (FR-11.4). Nothing shown comes from the index: every hit is
    re-checked against base and its excerpt cut from base (FR-13.3)."""
    since, until = _period(start, end, _cfg(request).timezone)
    toks = query_tokens(q)
    if not toks:
        raise ApiError(422, "no_words", NO_WORDS)

    def work() -> SearchResults:
        db.audit().append(actor=actor.name, purpose="view", op="search")
        holdings = db.conn(Store.HOLDINGS)
        stores = db.item_stores()
        matches: list[SearchMatch] = []
        hidden_items: set[str] = set()  # items, not passages (review M1)
        state: Literal["ok", "catching_up"] = "catching_up"
        index = db.index()
        if index is not None:
            st = index_status(index, holdings)
            if not (st.state == "catching_up" and st.reason == CATCHING_UP_WORDS):
                state = "ok"
            hits = search_index(index, q, layers=INDEXED_LAYERS, live_only=False, limit=200)
            refs = passage_refs(index, [h.passage_id for h in hits if h.passage_id is not None])
            seen: set[tuple[str, int]] = set()
            for h in hits:
                found: tuple[Item, str, str | None, str] | None = None
                if h.passage_id is not None and h.passage_id in refs:
                    ref = refs[h.passage_id]
                    got = checked(holdings, ref, layers=INDEXED_LAYERS, risk_ok=True)
                    if got is not None:
                        found = (got.item, ref.source, got.reading_kind, got.text)
                elif h.fact_entry_id is not None:
                    fact = _fact_hit(holdings, index, h.fact_entry_id)
                    if fact is not None:
                        found = (fact[0], "fact", None, fact[1])
                if found is None:
                    continue
                key = ("f", h.fact_entry_id or 0) if h.passage_id is None else ("p", h.passage_id)
                if key in seen:
                    continue
                seen.add(key)
                if not _shown(found[0], kind, since, until):
                    hidden_items.add(found[0].id)
                elif len(matches) < limit:
                    matches.append(_match(stores, *found, toks))
        locked_store = stores[Store.LOCKED]
        locked: list[SearchMatch] = []
        for item_id in search_locked(db.conn(Store.LOCKED), q, limit=200):
            item = locked_store.get(item_id)
            if item is None or item.text is None:
                continue
            if not _shown(item, kind, since, until):
                hidden_items.add(item.id)
            elif len(locked) < limit:
                locked.append(_match(stores, item, "original", None, item.text, toks))
        return SearchResults(
            matches=matches, locked_matches=locked, state=state, hidden=len(hidden_items)
        )

    return await db.run(work)


def _entity(e: entities.EntityOut) -> EntityOut:
    return EntityOut(id=e.id, kind=e.kind, name=e.name, items=e.items)


@router.get("/entities", response_model=EntityList, responses=_errors(422))
async def get_entities(
    db: Db,
    actor: Owner,
    kind: Literal["person", "place"] | None = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=entities.ENTITIES_LIMIT)] = 200,
) -> EntityList:
    """People and places found by Clear in own and external items (FR-4.1), the most
    mentioned first. `q` keeps the names that hold its words (case and width set aside).
    Every one is re-checked against base; nothing comes from the index but ids."""

    def work() -> EntityList:
        db.audit().append(actor=actor.name, purpose="view", op="entities.read")
        index = db.index()
        if index is None:
            return EntityList(entities=[], state="catching_up")
        holdings = db.conn(Store.HOLDINGS)
        st = index_status(index, holdings)
        behind = (st.state == "catching_up" and st.reason == CATCHING_UP_WORDS) or not (
            entities.grouped(index)
        )
        found = entities.list_entities(index, holdings, kind=kind, q=q or None, limit=limit)
        return EntityList(
            entities=[_entity(e) for e in found], state="catching_up" if behind else "ok"
        )

    return await db.run(work)


@router.get("/entities/{entity_id}", response_model=EntityView, responses=_errors(404))
async def get_entity(
    entity_id: Annotated[int, Path(ge=1, le=2**63 - 1)], db: Db, actor: Owner
) -> EntityView:
    """One person or place and its items in the order they happened (FR-4.4)."""

    def work() -> EntityView | None:
        db.audit().append(actor=actor.name, purpose="view", op="entities.read")
        index = db.index()
        if index is None:
            return None
        holdings = db.conn(Store.HOLDINGS)
        found = entities.get_entity(index, holdings, entity_id)
        if found is None:
            return None
        stores = db.item_stores()
        history = [
            EntityMention(
                item=ItemOut.of(r.item, _display(stores, r.item)),
                fact_id=r.fact_id,
                happened_at=r.happened_at,
            )
            for r in entities.entity_history(index, holdings, entity_id)
        ]
        return EntityView(entity=_entity(found), history=history)

    got = await db.run(work)
    if got is None:
        raise not_found()
    return got


def _scope_for(db: RequestDb, request: Request, start: date | None, end: date | None) -> Scope:
    since, until = _period(start, end, _cfg(request).timezone)
    try:
        layers = frozenset(load_settings(db.conn(Store.OPS)).layers) & frozenset(INDEXED_LAYERS)
    except RuntimeError:
        layers = frozenset()
    return Scope(layers, since, until)


def _quotes(db: RequestDb, ids: tuple[int, ...], scope: Scope) -> list[Quote] | None:
    """The quotes, each cut from base now; None if any passage changed since the answer."""
    index = db.index()
    if index is None:
        return None
    holdings = db.conn(Store.HOLDINGS)
    refs = passage_refs(index, ids)
    out: list[Quote] = []
    for pid in ids:
        ref = refs.get(pid)
        got = (
            None
            if ref is None or ref.source not in ("original", "reading")
            else checked(
                holdings,
                ref,
                layers=scope.layers,
                date_from=scope.date_from,
                date_to=scope.date_to,
            )
        )
        if ref is None or got is None:
            return None
        out.append(
            Quote(
                item=ItemOut.of(got.item, item_display(holdings, got.item)),
                passage_id=pid,
                text=got.text,
                source=cast(Any, ref.source),
                reading_kind=got.reading_kind,
                derived=ref.source == "reading",
                start=ref.start,
                end=ref.end,
            )
        )
    return out


@router.post("/ask", response_model=AskOut, responses=_errors(422))
async def post_ask(request: Request, body: AskIn, db: Db, actor: Owner) -> AskOut:
    """Quotes from the owner's own items that answer the question (FR-6.1, FR-6.2), or a plain
    sentence why there are none. The worker picks passages; the api cuts them from base. No
    connection is held while the worker works (Review Focus 3)."""

    def before() -> tuple[Scope, str | None]:
        db.audit().append(actor=actor.name, purpose="view", op="ask")
        return _scope_for(db, request, body.from_, body.to), stored_token(db.conn(Store.OPS))

    scope, token = await db.run(before)
    if not scope.layers:
        return AskOut(outcome="unavailable", reason=NO_LAYER, quotes=[])
    if token is None:
        return AskOut(outcome="unavailable", reason=NO_TOKEN, quotes=[])
    await db.release()
    got = await asyncio.to_thread(ask_worker, _cfg(request), token, body.question, scope)
    if isinstance(got, Unavailable):
        return AskOut(outcome="unavailable", reason=got.reason, quotes=[])
    if got.outcome != "answered":
        return AskOut(outcome=cast(Any, got.outcome), reason=got.reason, quotes=[])
    quotes = await db.run(lambda: _quotes(db, got.passage_ids, scope))
    if quotes is None:
        return AskOut(outcome="unavailable", reason=CHANGED, quotes=[])
    return AskOut(outcome="answered", reason=got.reason, quotes=quotes)


@router.post("/ask/summary", response_model=SummaryOut, responses=_errors(422))
async def post_ask_summary(request: Request, body: SummaryIn, db: Db, actor: Owner) -> SummaryOut:
    """A short answer written by AI from the quotes, only on request (FR-6.7). Shown only if
    every number, link and quoted phrase in it is in a quote it cites; never stored."""

    def before() -> tuple[Scope, str | None]:
        db.audit().append(actor=actor.name, purpose="view", op="ask.summary")
        return _scope_for(db, request, None, None), stored_token(db.conn(Store.OPS))

    scope, token = await db.run(before)
    reason: str | None = None
    text: str | None = None
    if not scope.layers:
        reason = NO_LAYER
    elif token is None:
        reason = NO_TOKEN
    else:
        await db.release()
        got = await asyncio.to_thread(
            summarise_worker, _cfg(request), token, body.question, body.passage_ids, scope
        )
        if isinstance(got, Unavailable):
            reason = got.reason
        else:
            text, reason = got.text, got.withheld_reason
    return SummaryOut(text=text, withheld_reason=reason, written_by="AI")


# --- actions, Today and the calendar (Phase 5) ---------------------------------------------------
# Reads of the action space and the owner's decisions, in the configured zone's local days. No
# route returns a count (FR-20.34). Actions live in holdings only: the locked store is never read.

_GATE_LINES: dict[str, Literal["up to date", "catching up"]] = {
    "up_to_date": "up to date",
    "catching_up": "catching up",
}
CALENDAR_MAX_DAYS = 62
ACTIONS_PAGE = 20


def _today(request: Request) -> tuple[date, str]:
    tz = _cfg(request).timezone
    return actions.local_today(_now(), tz), tz


def _action_outs(db: RequestDb, views: list[actions.ActionView]) -> list[ActionOut]:
    """Each action with its item, as the item list shows it."""
    stores = db.item_stores()
    holdings = stores[Store.HOLDINGS]
    shown: dict[str, ItemOut] = {}
    out = []
    for v in views:
        if v.item_id not in shown:
            item = holdings.get(v.item_id)
            if item is None:  # retracted meanwhile
                continue
            shown[v.item_id] = ItemOut.of(item, item_display(holdings.conn, item))
        out.append(ActionOut.of(v, shown[v.item_id]))
    return out


def _one(db: RequestDb, view: actions.ActionView | None) -> ActionOut:
    outs = [] if view is None else _action_outs(db, [view])
    if not outs:
        raise not_found()
    return outs[0]


@router.get("/today", response_model=TodayOut, responses=_errors())
async def get_today(request: Request, db: Db, actor: Owner) -> TodayOut:
    """FR-7.4, FR-20.8, FR-20.10: what is late, due within the notice days, deferred to today or
    starting today, then proposals while there is room; at most four, and whether there are
    more, never how many."""
    today, tz = _today(request)

    def work() -> TodayOut:
        db.audit().append(actor=actor.name, purpose="view", op="action.list")
        view = actions.today_view(db.conn(Store.HOLDINGS), today, tz=tz)
        return TodayOut(line=view.line, actions=_action_outs(db, view.actions), more=view.more)

    return await db.run(work)


@router.get(
    "/actions/next",
    response_model=ActionOut,
    responses={204: {"description": "Nothing else to go through"}, **_errors()},
)
async def get_next_action(
    request: Request,
    db: Db,
    actor: Owner,
    after: Annotated[str | None, Query(max_length=64)] = None,
) -> Response | ActionOut:
    """FR-7.8, FR-20.9: the one to go through after `after`: late, then due, then proposals, then
    the rest. One at a time; 204 when nothing else is left."""
    today, tz = _today(request)

    def work() -> ActionOut | None:
        db.audit().append(actor=actor.name, purpose="view", op="action.list")
        view = actions.next_to_work(db.conn(Store.HOLDINGS), today, after, tz=tz)
        return None if view is None else _one(db, view)

    got = await db.run(work)
    return Response(status_code=204) if got is None else got


@router.get("/actions", response_model=ActionPage, responses=_errors(422))
async def get_actions(
    request: Request,
    db: Db,
    actor: Owner,
    kind: ActionKind,
    before: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = ACTIONS_PAGE,
) -> ActionPage:
    """FR-7.2: the open and proposed actions of one kind, on demand, newest first; `waiting_on`
    is what others owe."""
    today, tz = _today(request)

    def work() -> ActionPage:
        db.audit().append(actor=actor.name, purpose="view", op="action.list")
        views = actions.by_kind(
            db.conn(Store.HOLDINGS), kind, today, before=before, limit=limit + 1, tz=tz
        )
        page = views[:limit]
        return ActionPage(
            actions=_action_outs(db, page),
            next_before=page[-1].id if len(views) > limit else None,
        )

    return await db.run(work)


@router.get("/actions/{action_id}", response_model=ActionOut, responses=_errors(404))
async def get_action(
    request: Request, action_id: Annotated[str, Path(max_length=64)], db: Db, actor: Owner
) -> ActionOut:
    today, tz = _today(request)

    def work() -> ActionOut:
        view = actions.get(db.conn(Store.HOLDINGS), action_id, today, tz=tz)
        if view is None:
            raise not_found()
        db.audit().append(actor=actor.name, purpose="view", op="action.read", item_id=view.item_id)
        return _one(db, view)

    return await db.run(work)


@router.get("/items/{item_id}/actions", response_model=ItemActions, responses=_errors(404))
async def get_item_actions(
    request: Request, item_id: Annotated[str, Path(max_length=64)], db: Db, actor: Owner
) -> ItemActions:
    """FR-18.11: an item's actions on the item, with state and why, closed ones included.
    An item that is not in holdings (gone, or locked: never read, so never an action) is 404."""
    today, tz = _today(request)

    def work() -> ItemActions | None:
        if db.item_stores()[Store.HOLDINGS].get(item_id) is None:
            return None
        db.audit().append(actor=actor.name, purpose="view", op="action.read", item_id=item_id)
        views = actions.for_item(db.conn(Store.HOLDINGS), item_id, today, tz=tz)
        return ItemActions(actions=_action_outs(db, views))

    got = await db.run(work)
    if got is None:
        raise not_found()
    return got


@router.post(
    "/actions/{action_id}/decision",
    response_model=ActionOut,
    responses=_errors(403, 404, 409, 422),
)
async def post_decision(
    request: Request,
    action_id: Annotated[str, Path(max_length=64)],
    body: DecisionIn,
    db: Db,
    actor: Owner,
) -> ActionOut:
    """FR-7.9, FR-18.2, FR-18.6, FR-18.18: one owner decision, if the action still holds
    `version` (Review Focus 2: a stale one is refused, never merged). One `change` row and one
    audit line `action.<op>`, purpose owner, no content."""
    today, tz = _today(request)
    d = actions.Decision(**body.model_dump())

    def work() -> ActionOut:
        view = actions.decide(
            db.conn(Store.HOLDINGS), db.audit(), action_id, d, actor, today, tz=tz
        )
        return _one(db, view)

    try:
        return await db.run(work)
    except actions.ActionNotFound:
        raise not_found() from None
    except actions.StaleDecision:
        raise ApiError(
            409,
            "stale_decision",
            "This action changed since you saw it. Nothing was changed: look at it again.",
        ) from None
    except actions.BadDecision as e:
        raise ApiError(422, "invalid_decision", f"Nothing was changed: {e}.") from None


def _month(today: date) -> tuple[date, date]:
    first = today.replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)
    return first, following - timedelta(days=1)


@router.get("/calendar", response_model=CalendarOut, responses=_errors(422))
async def get_calendar(
    request: Request,
    db: Db,
    actor: Owner,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
) -> CalendarOut:
    """The dated actions per local day, first to last inclusive, at most 62 days; this month by
    default. Just know included; withheld and closed left out; each day says whether it holds
    something late. Undated actions are named as a place, never counted (FR-20.12)."""
    today, tz = _today(request)
    default_first, default_last = _month(today)
    first, last = start or default_first, end or default_last
    if last < first:
        raise ApiError(422, "invalid_request", "The period ends before it starts.")
    if (last - first).days + 1 > CALENDAR_MAX_DAYS:
        raise ApiError(
            422, "invalid_request", f"Ask for at most {CALENDAR_MAX_DAYS} days at a time."
        )

    def work() -> CalendarOut:
        db.audit().append(actor=actor.name, purpose="view", op="action.list")
        cal = actions.calendar(db.conn(Store.HOLDINGS), first, last, today, tz=tz)
        return CalendarOut(
            first=cal.first,
            last=cal.last,
            today=cal.today,
            days=[
                CalendarDay(date=d.date, late=d.late, actions=_action_outs(db, d.actions))
                for d in cal.days
            ],
            undated=actions.UNDATED if cal.undated else None,
        )

    return await db.run(work)


@router.get("/settings/reminder", response_model=ReminderSettings, responses=_errors())
async def get_reminder_settings(db: Db, actor: Owner) -> ReminderSettings:
    r = await db.run(lambda: reminder.load(db.conn(Store.OPS)))
    return ReminderSettings(on=r.on, time=r.time)


@router.put("/settings/reminder", response_model=ReminderSettings, responses=_errors(403, 422))
async def put_reminder_settings(body: ReminderSettings, db: Db, actor: Owner) -> ReminderSettings:
    """NFR-8.6: the daily reminder on or off, and its local time. Only these two are settings."""

    def work() -> ReminderSettings:
        ops = db.conn(Store.OPS)
        db.audit().append(actor=actor.name, purpose="owner", op="settings.change")
        reminder.save(ops, reminder.Reminder(on=body.on, time=body.time))
        r = reminder.load(ops)
        return ReminderSettings(on=r.on, time=r.time)

    return await db.run(work)


# --- the phone reminder (Phase 5 Task 5) -------------------------------------------------------
# The api never sends and holds no push key: it keeps the phones' subscriptions and the owner's
# request for a test message in ops; the worker sends. No endpoint is ever logged or audited.

NOT_A_PUSH_SERVICE = "This push service is not one Clear sends to."


@router.get("/push/key", response_model=PushKey, responses=_errors())
async def get_push_key(db: Db, actor: Owner) -> PushKey:
    """The public key the worker wrote at its start, for the page's PushManager.subscribe."""
    return PushKey(public_key=await db.run(lambda: reminder.public_key(db.conn(Store.OPS))))


@router.post(
    "/push/subscriptions",
    status_code=201,
    response_class=Response,
    responses=_errors(403, 422),
)
async def post_push_subscription(
    request: Request, body: PushSubscriptionIn, db: Db, actor: Owner
) -> Response:
    """A phone turns reminders on: its subscription, kept by endpoint (the same endpoint again
    replaces its keys). Only the big push services' own https hosts (Review Focus 5)."""
    cfg = _cfg(request)
    if not push.endpoint_allowed(body.endpoint, plain_http_hosts=cfg.push_plain_http_hosts):
        raise ApiError(422, "invalid_request", NOT_A_PUSH_SERVICE)
    if not push.keys_valid(body.keys.p256dh, body.keys.auth):
        raise ApiError(422, "invalid_request", "This phone's push keys are not readable.")

    def work() -> None:
        db.audit().append(actor=actor.name, purpose="owner", op="push.subscribe")
        ops = db.conn(Store.OPS)
        push.subscribe(ops, body.endpoint, body.keys.p256dh, body.keys.auth, datetime.now(UTC))

    await db.run(work)
    return Response(status_code=201)


@router.delete(
    "/push/subscriptions", status_code=204, response_class=Response, responses=_errors(403, 422)
)
async def delete_push_subscription(body: PushEndpoint, db: Db, actor: Owner) -> Response:
    """This phone stops receiving reminders."""

    def work() -> None:
        db.audit().append(actor=actor.name, purpose="owner", op="push.unsubscribe")
        push.unsubscribe(db.conn(Store.OPS), body.endpoint)

    await db.run(work)
    return Response(status_code=204)


@router.post("/push/test", status_code=202, response_class=Response, responses=_errors(403))
async def post_push_test(request: Request, db: Db, actor: Owner) -> Response:
    """A test message, on the owner's request: the worker sends it within one cycle. It is not
    the daily message and does not count against it (FR-7.3)."""
    tz = _cfg(request).timezone

    def work() -> None:
        db.audit().append(actor=actor.name, purpose="owner", op="push.test")
        daily.want_test(db.conn(Store.OPS), _now(), tz)

    await db.run(work)
    return Response(status_code=202)
