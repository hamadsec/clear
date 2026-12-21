"""Every error is {"error": {"code", "message"}}, with a message a person can read."""

import re
import sqlite3

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

_VERSIONED = re.compile(r"^/v(\d+)(/|$)")

NOT_SET_UP_MESSAGE = (
    "Clear has no passphrase yet. On the computer running Clear, run: "
    "docker compose exec api python -m clear set-passphrase"
)


class ApiError(Exception):
    def __init__(
        self, status: int, code: str, message: str, *, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers


def error_response(
    status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status_code=status, headers=headers
    )


def not_signed_in() -> ApiError:
    return ApiError(401, "not_signed_in", "Sign in first. The session is missing or has expired.")


def not_found() -> ApiError:
    return ApiError(404, "not_found", "There is nothing here.")


def locked_item() -> ApiError:
    return ApiError(
        409, "locked", "This item is locked. Locked items are never sent to AI, so it is not read."
    )


def not_applied() -> ApiError:
    return ApiError(
        409,
        "not_applied",
        "Only an interpretation in use can be undone; this one was rejected or replaced.",
    )


def invalid_settings(message: str) -> ApiError:
    """A refusal from save_settings: a plain sentence of Clear's own, never stored content."""
    return ApiError(422, "invalid_settings", f"Nothing was changed: {message}.")


def settings_unreadable() -> ApiError:
    return ApiError(
        503,
        "settings_unreadable",
        "Clear could not read the moment its interpretation starts from. Restart the api to "
        "repair it: it is then set to the time of the restart, and items recorded before then "
        "wait until they are queued.",
    )


def storage_unavailable() -> ApiError:
    return ApiError(
        503,
        "storage_unavailable",
        "Clear could not save or read its data just now. Nothing was saved; try again.",
    )


async def _api_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)  # noqa: S101 - registered for ApiError only
    return error_response(exc.status, exc.code, exc.message, exc.headers)


async def _http_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, HTTPException)  # noqa: S101 - registered for HTTPException only
    if exc.status_code == 404:
        m = _VERSIONED.match(request.url.path)
        if m and m.group(1) != "1":
            return error_response(
                404,
                "unsupported_contract_version",
                f"This Clear speaks contract version v1 only; /v{m.group(1)}/ does not exist. "
                "Use /v1/.",
            )
        return error_response(404, "not_found", "There is nothing here.")
    if exc.status_code == 405:
        return error_response(405, "method_not_allowed", "That method is not allowed here.")
    return error_response(exc.status_code, "invalid_request", str(exc.detail))


async def _validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)  # noqa: S101 - registered for it only
    where = ", ".join(
        ".".join(str(p) for p in e.get("loc", ())) + f": {e.get('msg', '')}" for e in exc.errors()
    )
    return error_response(422, "invalid_request", f"The request is not valid ({where}).")


async def _storage_error(request: Request, exc: Exception) -> JSONResponse:
    e = storage_unavailable()
    return error_response(e.status, e.code, e.message)


def install(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(sqlite3.OperationalError, _storage_error)
    app.add_exception_handler(OSError, _storage_error)
