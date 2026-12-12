"""Passphrase, sessions and lockout (FR-1x sign-in).

The passphrase is set only from the PC (`python -m clear set-passphrase`); no web route sets it.
A session token is shown once; only its SHA-256 is stored.
"""

import hashlib
import math
import secrets
import sqlite3
from datetime import UTC, datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from clear.db import write_tx
from clear.layers import Actor

MIN_PASSPHRASE_CHARS = 12
MAX_FAILURES = 5
LOCKOUT = timedelta(minutes=15)
ATTEMPT_KEEP = timedelta(days=1)

_hasher = PasswordHasher()


class WeakPassphrase(Exception):
    """The passphrase is shorter than 12 characters."""


class WrongPassphrase(Exception):
    """The passphrase does not match."""


class NotSetUp(Exception):
    """No passphrase has been set yet."""


class TooManyAttempts(Exception):
    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(f"too many failed attempts; try again in {retry_after_seconds} seconds")
        self.retry_after_seconds = retry_after_seconds


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def _aware(now: datetime) -> None:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _stored_hash(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT value FROM setting WHERE key = 'passphrase_hash'").fetchone()
    return None if row is None else str(row["value"])


def is_set_up(conn: sqlite3.Connection) -> bool:
    return _stored_hash(conn) is not None


def set_passphrase(conn: sqlite3.Connection, passphrase: str) -> None:
    if len(passphrase) < MIN_PASSPHRASE_CHARS:
        raise WeakPassphrase(f"the passphrase must be at least {MIN_PASSPHRASE_CHARS} characters")
    hashed = _hasher.hash(passphrase)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO setting (key, value) VALUES ('passphrase_hash', ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (hashed,),
        )
        conn.execute("DELETE FROM session")


def sign_in(
    conn: sqlite3.Connection, passphrase: str, now: datetime, *, session_days: int = 30
) -> str:
    """Return a new session token, or raise NotSetUp, TooManyAttempts or WrongPassphrase."""
    _aware(now)
    stored = _stored_hash(conn)
    if stored is None:
        raise NotSetUp("no passphrase has been set")
    window_start = _stamp(now - LOCKOUT)
    with write_tx(conn):
        conn.execute("DELETE FROM sign_in_attempt WHERE at <= ?", (_stamp(now - ATTEMPT_KEEP),))
        conn.execute("DELETE FROM session WHERE expires_at <= ?", (_stamp(now),))
        recent = conn.execute(
            "SELECT at FROM sign_in_attempt WHERE ok = 0 AND at > ? ORDER BY at DESC LIMIT ?",
            (window_start, MAX_FAILURES),
        ).fetchall()
        if len(recent) >= MAX_FAILURES:
            # Leaving by exception rolls back the two cleanup deletes; they are only housekeeping.
            free_at = _parse(recent[-1]["at"]) + LOCKOUT
            raise TooManyAttempts(max(1, math.ceil((free_at - now).total_seconds())))
        # Reserve the attempt as a failure before checking, so parallel guesses are counted.
        attempt_id = conn.execute(
            "INSERT INTO sign_in_attempt (at, ok) VALUES (?, 0)", (_stamp(now),)
        ).lastrowid
    ok: bool
    try:
        ok = _hasher.verify(stored, passphrase)
    except VerificationError, InvalidHashError:
        ok = False
    if not ok:
        raise WrongPassphrase("wrong passphrase")
    token = secrets.token_urlsafe(32)
    with write_tx(conn):
        conn.execute("UPDATE sign_in_attempt SET ok = 1 WHERE rowid = ?", (attempt_id,))
        conn.execute(
            "INSERT INTO session (token_hash, created_at, expires_at) VALUES (?, ?, ?)",
            (_digest(token), _stamp(now), _stamp(now + timedelta(days=session_days))),
        )
    return token


def resolve_session(conn: sqlite3.Connection, token: str, now: datetime) -> Actor | None:
    _aware(now)
    row = conn.execute(
        "SELECT expires_at FROM session WHERE token_hash = ?", (_digest(token),)
    ).fetchone()
    if row is None or _stamp(now) >= row["expires_at"]:
        return None
    return Actor("owner", "owner")


def session_expires_at(conn: sqlite3.Connection, token: str) -> str | None:
    row = conn.execute(
        "SELECT expires_at FROM session WHERE token_hash = ?", (_digest(token),)
    ).fetchone()
    return None if row is None else str(row["expires_at"])


def sign_out(conn: sqlite3.Connection, token: str) -> None:
    with write_tx(conn):
        conn.execute("DELETE FROM session WHERE token_hash = ?", (_digest(token),))
