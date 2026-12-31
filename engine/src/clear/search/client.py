"""The api's side of askline, the one channel between the api and the worker (Architecture 6.2,
Phase 4 Task 3). Standard library only (`urllib.request`).

Each request carries the question, the permitted layers and the period, or a passage id list,
or the id of an item of holdings to forget: nothing else. The api never puts a locked item's
id, digest or text in one; locked matches come only from its own word search of locked.db.

A request never makes the api wait more than ASK_TIMEOUT_S in all, and every failure comes
back as `Unavailable` with a plain sentence. The question is content: it is never logged, and
no error here carries it.

The token: the api writes a fresh random one to ops.db at each start (`new_token`); the worker
reads it per request and compares (`server.py`). Only the api and the worker mount ops.
"""

import json
import secrets
import sqlite3
import threading
import urllib.error
import urllib.request
from typing import Any

from clear.config import Config
from clear.db import write_tx
from clear.search.ask import AskResult, Scope, SummaryResult, Unavailable

ASK_PORT = 8001
ASK_BODY_MAX = 8 * 1024
ASK_TIMEOUT_S = 30
FORGET_TIMEOUT_S = 5
REPLY_MAX = 64 * 1024
TOKEN_KEY = "ask.token"  # noqa: S105 - the setting's name, not a token
TOKEN_HEADER = "X-Clear-Ask-Token"  # noqa: S105 - a header name

UNREACHABLE = "Ask is unavailable: the worker cannot be reached; word search still works"
BUSY = "Ask is busy with two questions already; try again in a moment"
TIMED_OUT = f"Ask took longer than {ASK_TIMEOUT_S} seconds, so it was stopped; try again"
REFUSED = "Ask is unavailable: the worker refused the request; restarting Clear fixes this"
TOO_LONG = "Ask could not send a question this long; shorten it"
UNEXPECTED = "Ask is unavailable: the worker gave an answer Clear did not expect"
NO_TOKEN = "Ask is unavailable until the api has started once more"  # noqa: S105

_OUTCOMES = frozenset({"answered", "nothing", "unavailable", "catching_up"})
# No proxy from the environment: askline is an internal network of its own.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# --- the token --------------------------------------------------------------------------------


def new_token(ops: sqlite3.Connection) -> str:
    """A fresh random token (32 bytes, hex), written to ops.db `setting` (api start)."""
    token = secrets.token_hex(32)
    with write_tx(ops):
        ops.execute(
            "INSERT INTO setting (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (TOKEN_KEY, json.dumps(token)),
        )
    return token


def stored_token(ops: sqlite3.Connection) -> str | None:
    row = ops.execute("SELECT value FROM setting WHERE key = ?", (TOKEN_KEY,)).fetchone()
    if row is None:
        return None
    try:
        value = json.loads(row[0])
    except ValueError:
        return None
    return value if isinstance(value, str) and value else None


# --- one request ------------------------------------------------------------------------------


class _Failed(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _send(url: str, token: str, data: bytes, timeout: float) -> Any:
    """POST `data` (JSON) to `url`; the reply's JSON, {} for 204. Raises _Failed."""
    req = urllib.request.Request(  # noqa: S310 - the configured askline address, http only
        url,
        data=data,
        headers={"Content-Type": "application/json", TOKEN_HEADER: token},
        method="POST",
    )
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            if r.status == 204:
                return {}
            raw = r.read(REPLY_MAX + 1)
    except urllib.error.HTTPError as e:
        e.close()
        reason = {403: REFUSED, 413: TOO_LONG, 503: BUSY}.get(e.code, UNEXPECTED)
        raise _Failed(reason) from None
    except TimeoutError:
        raise _Failed(TIMED_OUT) from None
    except urllib.error.URLError, OSError:
        raise _Failed(UNREACHABLE) from None
    if len(raw) > REPLY_MAX:
        raise _Failed(UNEXPECTED)
    try:
        return json.loads(raw)
    except ValueError:
        raise _Failed(UNEXPECTED) from None


def _post(cfg: Config, path: str, token: str, body: dict[str, Any], timeout: float) -> Any:
    """The reply's JSON, or Unavailable. Never longer than `timeout` in all: the request runs on
    a thread of its own, which is left to finish alone if it is still waiting."""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if len(data) > ASK_BODY_MAX:
        return Unavailable(TOO_LONG)
    if not cfg.ask_url.startswith("http://"):
        return Unavailable(UNREACHABLE)
    box: dict[str, Any] = {}

    def go() -> None:
        try:
            box["reply"] = _send(cfg.ask_url.rstrip("/") + path, token, data, timeout)
        except _Failed as e:
            box["failed"] = e.reason
        except Exception:
            box["failed"] = UNEXPECTED

    t = threading.Thread(target=go, name="clear-askline", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return Unavailable(TIMED_OUT)
    if "failed" in box:
        return Unavailable(str(box["failed"]))
    return box.get("reply")


def _scope(scope: Scope) -> dict[str, Any]:
    return {
        "layers": sorted(scope.layers),
        "from": scope.date_from,
        "to": scope.date_to,
    }


def _ids(value: object) -> tuple[int, ...] | None:
    if not isinstance(value, list) or not all(
        isinstance(i, int) and not isinstance(i, bool) for i in value
    ):
        return None
    return tuple(value)


def ask_worker(cfg: Config, token: str, question: str, scope: Scope) -> AskResult | Unavailable:
    """The worker's answer: passage ids (the api cuts the quotes), or why there is none."""
    got = _post(cfg, "/ask", token, {"question": question, **_scope(scope)}, ASK_TIMEOUT_S)
    if isinstance(got, Unavailable):
        return got
    if not isinstance(got, dict):
        return Unavailable(UNEXPECTED)
    outcome, reason, tier = got.get("outcome"), got.get("reason"), got.get("tier")
    ids = _ids(got.get("passage_ids"))
    if (
        outcome not in _OUTCOMES
        or ids is None
        or not (reason is None or isinstance(reason, str))
        or tier not in (None, "working", "all")
    ):
        return Unavailable(UNEXPECTED)
    return AskResult(str(outcome), reason, tier, ids)


def summarise_worker(
    cfg: Config, token: str, question: str, passage_ids: list[int], scope: Scope
) -> SummaryResult | Unavailable:
    body = {"question": question, "passage_ids": list(passage_ids), **_scope(scope)}
    got = _post(cfg, "/summary", token, body, ASK_TIMEOUT_S)
    if isinstance(got, Unavailable):
        return got
    if not isinstance(got, dict):
        return Unavailable(UNEXPECTED)
    if isinstance(got.get("unavailable"), str):
        return Unavailable(got["unavailable"])
    text, withheld = got.get("text"), got.get("withheld_reason")
    if not (text is None or isinstance(text, str)) or not (
        withheld is None or isinstance(withheld, str)
    ):
        return Unavailable(UNEXPECTED)
    return SummaryResult(text, withheld)


def forget_worker(cfg: Config, token: str, item_id: str) -> None:
    """Ask the worker to forget a retracted item of holdings now; best effort, never raises.
    The daily check removes it anyway, and every read path re-checks base meanwhile."""
    try:
        _post(cfg, "/forget", token, {"item_id": item_id}, FORGET_TIMEOUT_S)
    except Exception:  # noqa: S110 - best effort by design
        pass
