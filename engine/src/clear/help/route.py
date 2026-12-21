"""The route to help (FR-16.8, Architecture 6.6).

Two signs of risk raise an item's `risk` flag: a match against the word list at capture (typed
text, locked text included, checked here by code) and a `flag_risk` in a derive proposal
(Task 6). Either way the item is kept as it is and marked; the route to help is shown before
anything else, and no notification is ever sent about it. Nothing is scored or trended.

The crisis contacts are configuration with a review date, never strings in code. With none
set, the page shows a generic line instead.

No quote ever leaves the item's own store: the flag row holds the item's id and a time.
"""

import json
import re
import sqlite3
import sys
import tomllib
import unicodedata
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any, Literal

from clear.db import write_tx

WORDS_FILE = Path(__file__).with_name("words.toml")
K_ROUTE = "help.route"
STALE_AFTER = timedelta(days=92)  # quarterly re-check (FR-16.8)
MAX_CONTACTS = 3
MAX_LABEL = 40
# Whole-string (fullmatch), nothing stripped: digits with single inner spaces, an optional +,
# starting and ending with a digit, 2 to 20 characters after any +.
NUMBER = re.compile(r"\+?[0-9](?:[0-9 ]{0,18}[0-9])")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# The review date may be the owner's local today, up to a day ahead of UTC's.
DATE_SLACK = timedelta(days=1)

ContactsState = Literal["ok", "not set", "due for review"]


@dataclass(frozen=True)
class Contact:
    label: str
    number: str


@dataclass(frozen=True)
class HelpRoute:
    contacts: tuple[Contact, ...]
    reviewed_on: str
    stale: bool  # reviewed_on is more than 92 days ago


# --- the word list -------------------------------------------------------------------------

_WORD = re.compile(r"\w+(?:'\w+)*")
# The text is folded and scanned in pieces of at most CHUNK characters, cut after a space or a
# punctuation mark, so a word is never split and memory stays bounded whatever the input:
# NFKC can turn one character into eighteen (U+FDFA).
CHUNK = 16_384
_CUT = re.compile(r"[\s.,;:!?()\[\]{}\"/\\|<>«»“”،۔؟]")
STEM = "*"  # on a single-word phrase: any word that starts with it matches


@cache
def _table() -> dict[int, str | None]:
    """Marks (Urdu vowel signs) and invisible joiners dropped; Arabic letter forms often typed
    for Urdu ones (yeh, alef maksura, kaf, heh) and do-chashmi heh typed for heh goal folded
    to them; curly apostrophes made straight. Both the text and the phrases are folded, so a
    fold never loses a match. Built once, so folding runs in C."""
    table: dict[int, str | None] = {
        cp: None
        for cp in range(sys.maxunicode + 1)
        if unicodedata.category(chr(cp)) in ("Mn", "Cf")
    }
    yeh, keheh, heh_goal = chr(0x06CC), chr(0x06A9), chr(0x06C1)
    table.update({0x064A: yeh, 0x0649: yeh, 0x0643: keheh, 0x0647: heh_goal, 0x06BE: heh_goal})
    table.update({0x2019: "'", 0x2018: "'", 0x02BC: "'"})
    return table


def _fold(text: str) -> str:
    """NFKC and case-fold, then the folds of `_table`."""
    text = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", text).casefold())
    return text.translate(_table())


def _token(word: str) -> str:
    """A possessive 's is not part of the word: "suicide's" is "suicide"."""
    return word[:-2] if word.endswith("'s") else word


def _words(text: str) -> list[str]:
    return [_token(w) for w in _WORD.findall(_fold(text))]


@dataclass(frozen=True)
class Phrases:
    phrases: frozenset[tuple[str, ...]]  # each phrase as its folded words
    longest: int  # words in the longest phrase
    ends: frozenset[str]  # the last word of every phrase
    stems: tuple[str, ...]  # single-word phrases marked with STEM: matched as a prefix


def compile_phrases(data: dict[str, Any]) -> Phrases:
    """The word list as parsed from words.toml. A STEM marker is allowed only at the end of a
    single-word phrase ("itsemurha*"), which is data, not a rules engine."""
    phrases: set[tuple[str, ...]] = set()
    stems: list[str] = []
    for lang in data.values():
        for raw in lang["phrases"]:
            words = _words(raw.rstrip(STEM))
            if not words:
                continue
            if raw.endswith(STEM):
                if len(words) != 1 or STEM in raw[:-1]:
                    raise ValueError(f"a stem marker is only for a single word: {raw!r}")
                stems.append(words[0])
            else:
                phrases.add(tuple(words))
    if not phrases:
        raise ValueError("the word list is empty")
    return Phrases(
        phrases=frozenset(phrases),
        longest=max(len(p) for p in phrases),
        ends=frozenset(p[-1] for p in phrases),
        stems=tuple(stems),
    )


@cache
def _phrases() -> Phrases:
    return compile_phrases(tomllib.loads(WORDS_FILE.read_text(encoding="utf-8")))


def _pieces(text: str) -> Iterator[str]:
    """The text in pieces of at most CHUNK characters, each cut just after a separator in its
    second half when there is one, so no word is split between two pieces."""
    start, size = 0, len(text)
    while start < size:
        end = min(start + CHUNK, size)
        if end < size:
            cut = None
            for cut in _CUT.finditer(text, start + CHUNK // 2, end):  # noqa: B007 - the last
                pass
            if cut is not None:
                end = cut.end()
        yield text[start:end]
        start = end


def matches_risk(text: str) -> bool:
    """True if `text` holds any phrase of the word list, in any of its languages, as whole
    words, or a word that starts with a listed stem. One pass, piece by piece, keeping only
    the last few words: linear time, and memory bounded whatever the input's size."""
    p = _phrases()
    last: deque[str] = deque(maxlen=p.longest)
    for piece in _pieces(text):
        for m in _WORD.finditer(_fold(piece)):
            word = _token(m.group())
            if p.stems and word.startswith(p.stems):
                return True
            last.append(word)
            if word not in p.ends:
                continue
            window = tuple(last)
            if any(window[-n:] in p.phrases for n in range(1, len(window) + 1)):
                return True
    return False


# --- the contacts --------------------------------------------------------------------------


def _check_contact(c: Contact) -> None:
    if (
        not isinstance(c.label, str)
        or not c.label.strip()
        or len(c.label) > MAX_LABEL
        or c.label != c.label.strip()
        or any(unicodedata.category(ch) in ("Cc", "Cf") for ch in c.label)
    ):
        raise ValueError(
            f"each contact needs a label of 1 to {MAX_LABEL} characters, with no spaces at "
            "either end and no control characters"
        )
    if not isinstance(c.number, str) or not NUMBER.fullmatch(c.number) or "  " in c.number:
        raise ValueError(
            "a contact number is digits with single spaces between them and an optional + at "
            "the start, 2 to 20 characters, starting and ending with a digit"
        )


def _day(reviewed_on: object) -> date:
    if not isinstance(reviewed_on, str) or not DAY.fullmatch(reviewed_on):
        raise ValueError("the review date must be a date written as YYYY-MM-DD")
    try:
        return date.fromisoformat(reviewed_on)
    except ValueError:
        raise ValueError("the review date must be a date written as YYYY-MM-DD") from None


def _today() -> date:
    return datetime.now(UTC).date()


def save_help_route(
    ops: sqlite3.Connection, contacts: tuple[Contact, ...], reviewed_on: str
) -> None:
    """Validate and store the crisis contacts and the date they were last checked. Refusals
    are ValueError with a plain sentence, and then nothing is written."""
    if len(contacts) > MAX_CONTACTS:
        raise ValueError(f"at most {MAX_CONTACTS} contacts")
    for c in contacts:
        _check_contact(c)
    if _day(reviewed_on) > _today() + DATE_SLACK:
        raise ValueError("the review date cannot be in the future")
    value = {
        "contacts": [{"label": c.label, "number": c.number} for c in contacts],
        "reviewed_on": reviewed_on,
    }
    with write_tx(ops):
        ops.execute(
            "INSERT INTO setting (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (K_ROUTE, json.dumps(value)),
        )


def _stored(raw: str) -> tuple[tuple[Contact, ...], date]:
    data: Any = json.loads(raw)
    contacts = tuple(Contact(label=c["label"], number=c["number"]) for c in data["contacts"])
    if len(contacts) > MAX_CONTACTS:
        raise ValueError("too many contacts")
    for c in contacts:
        _check_contact(c)
    return contacts, _day(data["reviewed_on"])


def help_route(ops: sqlite3.Connection, *, today: date | None = None) -> HelpRoute | None:
    """The contacts as stored, or None when none are set. A stored value that does not pass
    `save_help_route`'s checks counts as not set: the page then shows the generic line,
    never a number that was not checked."""
    row = ops.execute("SELECT value FROM setting WHERE key = ?", (K_ROUTE,)).fetchone()
    if row is None:
        return None
    try:
        contacts, day = _stored(row["value"])
    except Exception:  # any damage at all fails to the generic line
        return None
    if not contacts:
        return None
    stale = (today or _today()) - day > STALE_AFTER
    return HelpRoute(contacts=contacts, reviewed_on=day.isoformat(), stale=stale)


def contacts_state(ops: sqlite3.Connection) -> ContactsState:
    route = help_route(ops)
    if route is None:
        return "not set"
    return "due for review" if route.stale else "ok"


# --- the flags -----------------------------------------------------------------------------


def flag_word_list(conn: sqlite3.Connection, item_id: str) -> None:
    """Mark the item with a word-list risk flag. The caller holds `write_tx` on the item's
    own store, so the item and its flag are written together."""
    conn.execute(
        "INSERT OR IGNORE INTO item_flag (item_id, kind, source, proposal_id, at) "
        "VALUES (?, 'risk', 'word_list', NULL, ?)",
        (item_id, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
    )


def word_list_flagged(conn: sqlite3.Connection, item_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM item_flag WHERE item_id = ? AND kind = 'risk' AND source = 'word_list'",
        (item_id,),
    ).fetchone()
    return row is not None


_PENDING = "SELECT 1 FROM item_flag WHERE kind = 'risk' AND seen_at IS NULL LIMIT 1"


def pending_risk(holdings: sqlite3.Connection, locked: sqlite3.Connection) -> bool:
    """True if either store holds a risk flag the owner has not yet been shown the route for."""
    return any(conn.execute(_PENDING).fetchone() is not None for conn in (holdings, locked))


def mark_seen(holdings: sqlite3.Connection, locked: sqlite3.Connection) -> None:
    """The route has been shown: every pending risk flag is seen. The flags stay."""
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    for conn in (holdings, locked):
        with write_tx(conn):
            conn.execute(
                "UPDATE item_flag SET seen_at = ? WHERE kind = 'risk' AND seen_at IS NULL",
                (now,),
            )
