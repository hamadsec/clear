"""Contract v1 routes: thin HTTP wrappers over capture, items, runs and auth.

Each request gets its own SQLite connections and its own worker thread: every database and
file call of the request runs on that one thread, so no connection ever crosses threads, and
the event loop is never blocked by disk or by a waiting write lock.
"""

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import FileResponse
from starlette.requests import ClientDisconnect

from clear import __version__
from clear.api.errors import (
    NOT_SET_UP_MESSAGE,
    ApiError,
    not_found,
    not_signed_in,
    storage_unavailable,
)
from clear.api.form import read_capture_form
from clear.api.schemas import (
    CaptureOut,
    ErrorBody,
    Health,
    HelpRouteOut,
    HelpRouteState,
    ImportList,
    ImportOut,
    ImportWithReport,
    ItemOut,
    ItemPage,
    ItemWithText,
    LastRun,
    Meta,
    Reverted,
    RunOut,
    RunResult,
    Runs,
    ServiceOut,
    SessionInfo,
    SignIn,
    Status,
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
    list_items,
    max_upload_bytes,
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
from clear.items import Item, ItemStore
from clear.layers import Actor
from clear.runs import last_run, runs_on_day, status
from clear.stores import Store, artifact_root, db_path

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
        if store not in self._conns:
            self._conns[store] = open_db(db_path(self.cfg, store))
        return self._conns[store]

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

    async def aclose(self) -> None:
        try:
            await self.run(self._close)
        finally:
            self._executor.shutdown(wait=False)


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
async def meta() -> Meta:
    return Meta(contract=CONTRACT, engine=__version__)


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

    def work() -> tuple[Item, bool, HelpRouteOut | None]:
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
        return item, created, route

    try:
        item, created, route = await db.run(work)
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
    return CaptureOut(**ItemOut.of(item).model_dump(), help_route=route)


@router.get("/items", response_model=ItemPage, responses=_errors(422))
async def get_items(
    db: Db,
    actor: Owner,
    before: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> ItemPage:
    items, next_before = await db.run(
        lambda: list_items(db.item_stores(), db.audit(), actor=actor, before=before, limit=limit)
    )
    return ItemPage(items=[ItemOut.of(i) for i in items], next_before=next_before)


@router.get("/items/{item_id}", response_model=ItemWithText, responses=_errors(404))
async def get_item(item_id: str, db: Db, actor: Owner) -> ItemWithText:
    item = await db.run(
        lambda: read_item(db.item_stores(), db.audit(), actor=actor, item_id=item_id)
    )
    if item is None:
        raise not_found()
    return ItemWithText.with_text(item)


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
async def delete_item(item_id: str, db: Db, actor: Owner) -> Response:
    done = await db.run(lambda: retract(db.item_stores(), db.audit(), actor=actor, item_id=item_id))
    if not done:
        raise not_found()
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
