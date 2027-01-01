"""The worker reads and interprets (Task 7): one item at a time, every outcome mapped.

`interpret_cycle` takes at most one item: it reads it (by code, or by a model point) and then
derives facts from each chunk of its text, applying each proposal in its own short write
transaction. No model call is made inside a transaction; the item's rows are written only after
the call has returned (Phase 1 carry). Every way a step can end is in `_Job._settle`, the one
table of outcomes (pre-flight F5):

| Outcome                                   | The item                                          |
|-------------------------------------------|---------------------------------------------------|
| NotReadable(reason)                       | 'nothing_to_read', that reason                    |
| ArtifactMissing / ArtifactDamaged         | 'failed', FILE_PROBLEM (CON-6.3)                  |
| cap_reached, no_key, key_invalid,         | unchanged ('waiting', no attempt); the cycle      |
|   out_of_credit                           |   returns 'paused' with a plain status            |
| disabled                                  | 'waiting', "<point> is switched off", a day later |
| refused                                   | 'waiting', "the account does not allow model <m>" |
|                                           |   (or the point's own sentence), a day later      |
| bad_request "this recording's format …"   | 'waiting', that reason, a day later (no attempt)  |
| bad_request, any other                    | 'failed' at once, the kind's or point's sentence  |
|   (a scan cut short at its largest budget, |   ("too long to read in one call", 0.3.4)         |
|   or longer than a reading may be)         |                                                   |
| rate_limited, unavailable, cut_short,     | an attempt counted; 'waiting' until BACKOFF (or   |
|   not_json, and any unexpected error      |   Retry-After, if later); 'failed' at MAX_ATTEMPTS|
| BadProposal / a rule rejects a proposal   | that chunk ends; the item 'done', with the reason |

The owner's request wins over a pass already running (Task 9 review I1). Every write to the
item's state raises its `version` by one; the job writes only while the state is at the version
it last read or wrote, and checks it (and that the item is still visible, unlocked and of a
permitted layer) before each paid call and in each apply transaction. If the owner reinterpreted,
reverted, queued, locked or retracted the item meanwhile, the job stops: it sends nothing more,
applies no further chunk (a reply in flight is dropped, but for its sign of risk) and writes no
state. Chunks this pass applied before the change stay as applied, each whole in its own
transaction; a reinterpretation's next pass supersedes them (F8), and a revert undoes them.

A sign of risk is never lost (FR-16.8): a reply outside the vocabulary is recorded with
`record_bad_proposal`, and a reply cut short with `record_risk`, before anything else is done
with the error. And the word list is a second net that needs no model (final review I1): every
source text is checked as soon as it exists, before any model is called for it or the reading
can pause: an item's own text (an imported note, the backlog included) when it is first marked,
even while reading is paused, and again when it is taken; a code reading of a PDF or Word file
as soon as it is made; a photo's text or a transcript as soon as it comes back.

Nothing in this module writes content to ops, the audit log or stderr: only counts,
identifiers, kinds, fixed sentences and exception class names.
"""

import hashlib
import json
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from clear.artifacts import ArtifactDamaged, ArtifactMissing, ArtifactStore
from clear.audit import AuditLog
from clear.config import Config
from clear.db import write_tx
from clear.help.route import matches_risk
from clear.interpret import queue
from clear.interpret.apply import (
    apply_proposal,
    current_readings,
    record_bad_proposal,
    record_reading,
    record_risk,
    record_word_list,
)
from clear.interpret.catalog import refresh_catalog
from clear.interpret.openrouter import SENTENCES, ModelError, OpenRouter, Reply, Transport
from clear.interpret.points import (
    AUDIO_UNREADABLE,
    DERIVE_CHUNK_CHARS,
    DERIVE_MAX_CHUNKS,
    SCAN_MAX_PAGES,
    SEND_MAX_BYTES,
    TOO_LARGE,
    TOO_LONG,
    BadProposal,
    audio_format,
    chunks,
    derive,
    read_image,
    read_scan,
    transcribe,
)
from clear.interpret.queue import BACKOFF, MAX_ATTEMPTS, next_item, stamp
from clear.interpret.readers import (
    NO_READER,
    PAGES_CUT,
    PDF_MAX_PAGES,
    TEXT_MAX_CHARS,
    NotReadable,
    docx_read,
    pdf_text,
    plan_for,
)
from clear.interpret.schemas import VOCABULARY, ReadingOut
from clear.interpret.settings import (
    LOOP_POINTS,
    POINTS,
    READABLE_LAYERS,
    InterpretSettings,
    KeySlot,
    Point,
    key_problem,
    load_settings,
)
from clear.interpret.spend import month_spent
from clear.items import _VISIBLE, Item, ItemStore
from clear.runs import last_run, record_run

__all__ = [
    "BACKOFF",
    "LOOP_POINTS",
    "MAX_ATTEMPTS",
    "Cycle",
    "Worker",
    "interpret_cycle",
    "mark_new",
]

WAIT_A_DAY = timedelta(days=1)
CREDIT_RECHECK = timedelta(hours=1)  # a 402 is not billed; asked again at most hourly
IN_FLIGHT_AGE = timedelta(minutes=5)  # past any live call (the client's 120 s, twice) + margin
CATALOG_EVERY = timedelta(days=1)
CATALOG_RETRY = timedelta(minutes=10)  # after a failed refresh

FILE_PROBLEM = "the stored file is missing or does not match its digest"
NO_TEXT = "no text was found in it"
TEXT_CUT = f"only the first {TEXT_MAX_CHARS:,} characters were read"
SCAN_SKIPPED = f"the scanned pages were not read: {TOO_LONG}"
CHUNKS_CUT = (
    f"only the first {DERIVE_CHUNK_CHARS * DERIVE_MAX_CHUNKS:,} characters were interpreted"
)
REJECTED = "one interpretation was rejected: "
UNEXPECTED = "an unexpected error stopped this item"
# An attempt is counted when an item is taken, before any paid step (review I1), so an item
# that stops the worker itself (out of memory, a crash) backs off and in the end gives up.
INTERRUPTED = "reading stopped part-way through; it is tried again later"
CRASHED = "stopped the reader each time it was tried"
SETTINGS_BUSY = "the interpretation settings could not be read just now; trying again next cycle"

# The worker's status, recorded in its run rows for the api to show (Task 9).
READY = "ready"
OFF_NO_KEY = "off: no key"
NO_CAP = "paused: no monthly limit set"
CAP_REACHED = "paused: monthly limit reached"
# Plain words, never a kind's code (Task 7 M8).
KEY_REFUSED = "paused: OpenRouter did not accept the key; check it, then it is tried again"
OUT_OF_CREDIT = "paused: the OpenRouter account is out of credit; it is asked again hourly"
NO_CATALOG = "paused: the list of models the key allows could not be fetched yet"
SETTINGS_UNREADABLE = "paused: the interpretation settings cannot be read"
FROM_DAMAGED = (
    "the stored moment interpretation starts from is missing or damaged, so nothing is read; "
    "restarting the api sets it to the time of the restart, and items recorded before then "
    "wait until they are queued"
)

_PAUSE_KINDS = frozenset({"cap_reached", "no_key", "key_invalid", "out_of_credit"})
_DONE_STATES = frozenset({"done", "nothing_to_read", "failed"})

Result = Literal["did_one", "idle", "paused"]


def _say(text: str) -> None:
    """One line on stderr: a fixed sentence and at most an exception's class name."""
    print(text, file=sys.stderr)


def _risky(text: str) -> bool:
    """The word-list check, fail-safe as the capture's is: if it cannot run, the text counts
    as a match, since an unneeded help card costs less than a missed disclosure (FR-16.8).
    Bounded memory: the matcher reads the text piece by piece."""
    try:
        return matches_risk(text)
    except Exception as e:
        _say(f"The word-list check could not run ({type(e).__name__}); treated as a match.")
        return True


def check_words(
    holdings: sqlite3.Connection, audit: AuditLog, item_id: str, text: str | None
) -> None:
    """Raise the item's word-list risk flag if `text` matches (final review I1)."""
    if text and _risky(text):
        record_word_list(holdings, audit, item_id=item_id)


def mark_new(
    holdings: sqlite3.Connection, s: InterpretSettings, now: datetime, *, audit: AuditLog
) -> list[str]:
    """`queue.mark_new`, then the word list over the own text of each item it marked: typed
    notes and imported ones, held or waiting. Run before any key, cap or catalog check, so an
    imported disclosure shows the route to help even while reading is paused or switched off.
    Locked items are never marked. One item's text is held at a time."""
    marked = queue.mark_new(holdings, s, now)
    for item_id in marked:
        row = holdings.execute(
            "SELECT o.text FROM original o JOIN item i ON i.id = o.item_id "  # noqa: S608
            f"WHERE o.item_id = ? AND o.text IS NOT NULL AND {_VISIBLE} AND i.layer != 'locked'",
            (item_id,),
        ).fetchone()
        if row is not None:
            check_words(holdings, audit, item_id, row["text"])
    return marked


@dataclass
class Cycle:
    """One worker cycle: the items already tried (each at most once, pre-flight F5), counts for
    the run row, the pause status if the cycle paused, and `cap_block`: the (cap, month spend)
    at which a call last found no room, so an unchanged cap and spend pause at once."""

    tried: set[str] = field(default_factory=set)
    items: int = 0
    readings: int = 0
    proposals_applied: int = 0
    proposals_rejected: int = 0
    status: str | None = None
    cap_block: tuple[float, float] | None = None
    beat: Callable[[], None] | None = None  # the heartbeat, between steps of a long item

    def progress(self) -> None:
        if self.beat is not None:
            self.beat()


def _pause_status(kind: str, s: InterpretSettings) -> str:
    if kind == "no_key":
        return OFF_NO_KEY
    if kind == "cap_reached":
        return NO_CAP if s.cap_usd is None else CAP_REACHED
    return KEY_REFUSED if kind == "key_invalid" else OUT_OF_CREDIT  # the last two of _PAUSE_KINDS


def _loop_slots(s: InterpretSettings) -> list[KeySlot]:
    return sorted({s.points[p].key_slot for p in LOOP_POINTS if s.points[p].enabled})


def _paused(
    cfg: Config,
    ops: sqlite3.Connection,
    or_: OpenRouter,
    s: InterpretSettings,
    now: datetime,
    cap_block: tuple[float, float] | None,
) -> str | None:
    """Why nothing can be sent now, checked before an item is chosen (pre-flight F15): no key,
    a key refused, no list of allowed models yet, no cap, or no room under it. None: go on.
    With every point the loop calls switched off, nothing is needed (CON-5.5)."""
    slots = _loop_slots(s)
    if not slots:
        return None
    for slot in slots:
        if or_.key(slot) is None:
            return OFF_NO_KEY
        row = ops.execute(
            "SELECT state, checked_at FROM key_status WHERE key_slot = ?", (slot,)
        ).fetchone()
        if row is not None and row["state"] == "invalid":
            return KEY_REFUSED
        if (
            row is not None
            and row["state"] == "out_of_credit"
            and row["checked_at"] > stamp(now - CREDIT_RECHECK)
        ):
            return OUT_OF_CREDIT
        catalog = ops.execute(
            "SELECT 1 FROM model_catalog WHERE key_slot = ? LIMIT 1", (slot,)
        ).fetchone()
        if catalog is None:
            return NO_CATALOG
    if s.cap_usd is None:
        return NO_CAP
    spent = month_spent(ops, tz=cfg.timezone, now=now)
    if spent >= s.cap_usd or cap_block == (s.cap_usd, spent):
        return CAP_REACHED
    return None


def interpret_cycle(
    cfg: Config,
    holdings: sqlite3.Connection,
    artifacts: ArtifactStore,
    ops: sqlite3.Connection,
    audit: AuditLog,
    or_: OpenRouter,
    s: InterpretSettings,
    now: datetime,
    *,
    cycle: Cycle | None = None,
) -> Result:
    """Interpret at most one item. 'paused': nothing can be sent now (`cycle.status` says why);
    'idle': nothing is due; 'did_one': an item was taken, whatever came of it. Never raises for
    one item's sake: one bad item cannot stop the next (Review Focus 2)."""
    c = cycle if cycle is not None else Cycle()
    pause = _paused(cfg, ops, or_, s, now, c.cap_block)
    if pause is not None:
        c.status = pause
        return "paused"
    item_id = next_item(holdings, s, now, exclude=c.tried)
    if item_id is None:
        return "idle"
    c.tried.add(item_id)
    c.items += 1
    prior = _claim(holdings, item_id, now)
    if prior is None:  # gone, or given up after stopping the reader each time
        return "did_one"
    job = _Job(cfg, holdings, artifacts, ops, audit, or_, s, now, c, item_id, *prior)
    pause = job.run()
    if pause is not None:
        c.status = pause
        return "paused"
    return "did_one"


def _claim(
    holdings: sqlite3.Connection, item_id: str, now: datetime
) -> tuple[int, str | None, str | None, int] | None:
    """Count an attempt for the item and push its next try back, in its own committed write,
    before anything is read or sent (review I1). Should the worker die on the item, the item is
    then not first again at the restart: it waits its backoff, the next item goes on, and after
    MAX_ATTEMPTS it is 'failed' with CRASHED. Every outcome then sets the state again; those that
    count no attempt put back what is returned here: (attempts, next_try_at, reason) before,
    and the state's version after this write. None: the item has no state (gone) or has used up
    its attempts."""
    with write_tx(holdings):
        row = holdings.execute(
            "SELECT attempts, next_try_at, reason, version FROM interpret_state WHERE item_id = ?",
            (item_id,),
        ).fetchone()
        if row is None:
            return None
        before = int(row["attempts"])
        if before >= MAX_ATTEMPTS:
            holdings.execute(
                "UPDATE interpret_state SET status = 'failed', reason = ?, step = NULL, "
                "next_try_at = NULL, wait_for_settings = 0, version = version + 1, "
                "updated_at = ? WHERE item_id = ?",
                (CRASHED, stamp(now), item_id),
            )
            return None
        attempts = before + 1
        wait = BACKOFF[min(attempts, len(BACKOFF)) - 1]
        holdings.execute(
            "UPDATE interpret_state SET attempts = ?, next_try_at = ?, reason = ?, "
            "wait_for_settings = 0, version = version + 1, updated_at = ? WHERE item_id = ?",
            (attempts, stamp(now + wait), INTERRUPTED, stamp(now), item_id),
        )
    return before, row["next_try_at"], row["reason"], int(row["version"]) + 1


def _cuts(readings: list[Any]) -> list[str]:
    """What the readings of a pass leave out, from what is stored with them, so a resumed pass
    says it as a first pass does (carry 7, review I2). A page cut is keyed on the page count
    (Task 5 review M2); a text cut on a code reading held at exactly TEXT_MAX_CHARS, the length
    the readers cut to."""
    if any((r["pages"] or 0) > PDF_MAX_PAGES for r in readings):
        return [PAGES_CUT]
    if any(
        r["kind"] in ("pdf-text", "docx-text") and len(r["text"]) >= TEXT_MAX_CHARS
        for r in readings
    ):
        return [TEXT_CUT]
    return []


class _Gone(Exception):
    """The item was retracted, its import reverted, or it is no longer readable; or the owner
    changed its state while the job was on it (Task 9 review I1). Nothing more is written."""


Source = tuple[str | None, str]  # (reading id, or None for the original text; the text)


def _coded(kind: str, text: str, pages: int | None = None) -> dict[str, Any]:
    return {
        "kind": kind,
        "mechanism": "code",
        "text": text,
        "model": None,
        "provider": None,
        "confidence": None,
        "language": None,
        "pages": pages,
    }


def _judged(kind: str, out: ReadingOut, reply: Reply, pages: int | None = None) -> dict[str, Any]:
    return {
        "kind": kind,
        "mechanism": "judgement",
        "text": out.text,
        "model": reply.model,
        "provider": reply.provider,
        "confidence": out.confidence,
        "language": out.language,
        "pages": pages,
    }


def _marks(values: frozenset[str]) -> str:
    return ",".join("?" * len(values))


@dataclass
class _Job:
    cfg: Config
    holdings: sqlite3.Connection
    artifacts: ArtifactStore
    ops: sqlite3.Connection
    audit: AuditLog
    or_: OpenRouter
    s: InterpretSettings
    now: datetime
    cycle: Cycle
    item_id: str
    prior_attempts: int = 0  # the state before `_claim`, put back by outcomes that count none
    prior_next: str | None = None
    prior_reason: str | None = None
    version: int = 0  # the state's version this job last read or wrote (Task 9 review I1)
    point: Point = "derive"  # the point being called, for the reason if it fails
    model: str = ""
    notes: list[str] = field(default_factory=list)  # cuts, in order: the item's reason

    def run(self) -> str | None:
        """Interpret the item; the pause status if reading must pause, else None."""
        try:
            self._interpret()
        except _Gone:
            return None
        except Exception as e:  # every outcome, expected or not, is settled for this item
            try:
                return self._settle(e)
            except Exception as again:
                _say(
                    f"An item's state could not be recorded ({type(again).__name__}); "
                    "it is tried again next cycle."
                )
        return None

    # --- the steps -------------------------------------------------------------------------

    def _interpret(self) -> None:
        item = ItemStore(self.holdings, self.artifacts).get(self.item_id)
        if item is None or item.layer not in self.s.layers or item.layer not in READABLE_LAYERS:
            raise _Gone
        plan, why = plan_for(item)
        if plan == "nothing":
            raise NotReadable(why or NO_READER)
        row = self.holdings.execute(
            "SELECT step FROM interpret_state WHERE item_id = ?", (self.item_id,)
        ).fetchone()
        if row is None:
            raise _Gone
        if plan == "derive_text":
            if item.text is None:
                raise NotReadable(NO_TEXT)
            sources: list[Source] = [(None, item.text)]
            self._check_words(item.text)
        else:
            sources = self._this_pass() if row["step"] == "derive" else []
            for _, text in sources:
                self._check_words(text)
            sources = sources or self._read(item, plan)  # `_read` checks each text it makes
        self._derive(item, sources)

    def _check_words(self, text: str) -> None:
        """The word list over one source text, before any model is called for it."""
        check_words(self.holdings, self.audit, self.item_id, text)

    def _this_pass(self) -> list[Source]:
        """The readings a pass already made (pre-flight F8: a pass that finds step 'derive' does
        not read again): the newest current reading of each kind."""
        newest: dict[str, sqlite3.Row] = {}
        for r in current_readings(self.holdings, self.item_id):
            newest[r["kind"]] = r
        rows = sorted(newest.values(), key=lambda r: (r["created_at"], r["id"]))
        self._note(*_cuts(rows))
        return [(str(r["id"]), str(r["text"])) for r in rows]

    def _note(self, *sentences: str) -> None:
        for sentence in sentences:
            if sentence not in self.notes:
                self.notes.append(sentence)

    def _mine(self) -> None:
        """Before each paid call: the item is still this job's to read. Its state is at the
        version the job last read or wrote, and it is visible, unlocked and of a permitted
        layer. Otherwise the owner (or a retraction, a revert or a lock) has changed it: stop."""
        row = self.holdings.execute(
            "SELECT s.version, i.layer FROM interpret_state s JOIN item i ON i.id = s.item_id "  # noqa: S608
            f"WHERE s.item_id = ? AND {_VISIBLE}",
            (self.item_id,),
        ).fetchone()
        if (
            row is None
            or int(row["version"]) != self.version
            or row["layer"] not in (self.s.layers & READABLE_LAYERS)
        ):
            raise _Gone

    def _need(self, point: Point, *, scan: bool = False) -> None:
        self._mine()
        ps = self.s.points[point]
        self.point = point
        self.model = (ps.scan_model or ps.model) if scan else ps.model
        if not ps.enabled:
            raise ModelError("disabled")  # nothing is sent, and no row is written

    def _verified(self, item: Item) -> Path:
        if item.artifact_digest is None:
            raise ArtifactMissing("no stored file")
        self.artifacts.verify(item.artifact_digest)
        return self.artifacts.path(item.artifact_digest)

    def _bytes(self, item: Item) -> bytes:
        """The file's bytes, checked against its digest, for a model to be sent. Never read
        when the file is larger than a model can be sent (pre-flight F17)."""
        if item.byte_size > SEND_MAX_BYTES:
            raise ModelError("bad_request", reason=TOO_LARGE)
        if item.artifact_digest is None:
            raise ArtifactMissing("no stored file")
        path = self.artifacts.path(item.artifact_digest)
        try:
            if path.stat().st_size > SEND_MAX_BYTES:
                raise ArtifactDamaged("larger than recorded")
            data = path.read_bytes()
        except FileNotFoundError:
            data = None
        if data is None:
            raise ArtifactMissing("the stored file is missing")
        if hashlib.sha256(data).hexdigest() != item.artifact_digest:
            raise ArtifactDamaged("the stored file does not match its digest")
        return data

    def _read(self, item: Item, plan: str) -> list[Source]:
        """Read the item anew; each reading is recorded only once every one has been made, so a
        pass that stops part-way reads again rather than half-reading."""
        records: list[dict[str, Any]] = []
        digest = item.artifact_digest
        if plan == "pdf":
            pdf = pdf_text(self._verified(item))
            self._check_words(pdf.text)  # before the scan, which may be switched off or refused
            if pdf.pages > PDF_MAX_PAGES:  # a page cut, not any cut (Task 5 review M2)
                self.notes.append(PAGES_CUT)
            elif pdf.truncated:
                self.notes.append(TEXT_CUT)
            if pdf.text.strip():
                records.append(_coded("pdf-text", pdf.text, pdf.pages))
            if pdf.scanned_pages > 0 and pdf.pages > SCAN_MAX_PAGES:
                # Too long to read in one call (0.3.4): nothing is sent; its text is kept.
                if not records:
                    raise NotReadable(TOO_LONG)
                self.notes.append(SCAN_SKIPPED)
            elif pdf.scanned_pages > 0:  # the whole file, once: scanned pages are not lost
                self._need("read", scan=True)
                data = self._bytes(item)
                out, reply = read_scan(
                    self.or_, item_id=item.id, digest=digest, pdf=data, pages=pdf.pages
                )
                del data
                self._check_words(out.text)
                # Recorded first: the scan covers the whole file, so a pass that stops between
                # the two records resumes from it and nothing on the scanned pages is lost.
                records.insert(0, _judged("scan-text", out, reply, pdf.pages))
        elif plan == "docx":
            text, cut = docx_read(self._verified(item))
            self._check_words(text)
            if cut:
                self.notes.append(TEXT_CUT)
            if text.strip():
                records.append(_coded("docx-text", text))
        elif plan == "read_image":
            self._need("read")
            data = self._bytes(item)
            out, reply = read_image(
                self.or_, item_id=item.id, digest=digest, data=data, media_type=item.media_type
            )
            del data  # the file's bytes are not kept past the send (Task 11 carry)
            self._check_words(out.text)
            records.append(_judged("image-text", out, reply))
        elif plan == "transcribe":
            fmt = audio_format(item.media_type)  # a format no model takes waits (carry 5)
            self._need("transcribe")
            data = self._bytes(item)
            out, reply = transcribe(
                self.or_, item_id=item.id, digest=digest, audio=data, audio_format=fmt
            )
            del data
            self._check_words(out.text)
            records.append(_judged("transcript", out, reply))
        if not records:
            raise NotReadable(NO_TEXT)
        self._note(*_cuts(records))
        sources: list[Source] = []
        for r in records:
            reading_id = record_reading(
                self.holdings, self.audit, item_id=item.id, state_version=self.version, **r
            )
            if reading_id is None:
                raise _Gone
            self.version += 1
            self.cycle.readings += 1
            sources.append((reading_id, r["text"]))
        self.cycle.progress()
        return sources

    def _exists(self, sql: str, pass_ids: frozenset[str]) -> bool:
        row = self.holdings.execute(sql, (self.item_id, VOCABULARY, *pass_ids)).fetchone()
        return row is not None

    def _derive(self, item: Item, sources: list[Source]) -> None:
        """Derive facts from each chunk of each source, then mark the item done.

        A pass replaces the item's earlier interpretation (pre-flight F8): its first applied
        chunk supersedes what came before, in the same transaction. A chunk this pass already
        proposed for one of its readings is not derived again, so a resumed pass is not paid
        for twice. A resumed pass over the original text derives it again, and its first
        applied chunk supersedes what the interrupted pass applied.

        Only proposals of the current vocabulary belong to this pass: an item queued to have
        its next actions proposed (Phase 5, D1) derives its current readings again in derive/2,
        and its first applied chunk supersedes the derive/1 interpretation of the same
        readings."""
        pass_ids = frozenset(rid for rid, _ in sources if rid is not None)
        marks = _marks(pass_ids)
        earlier = self.holdings.execute(
            f"SELECT reading_id, chunk, status, reason FROM proposal "  # noqa: S608
            f"WHERE item_id = ? AND vocabulary = ? AND reading_id IN ({marks}) "
            f"ORDER BY created_at, id",
            (self.item_id, VOCABULARY, *pass_ids),
        ).fetchall()
        done = {(r["reading_id"], r["chunk"]) for r in earlier}
        # A resumed pass keeps the reasons of the chunks it already had rejected (review M2).
        rejected: list[str] = [
            str(r["reason"]) for r in earlier if r["status"] == "rejected" and r["reason"]
        ]
        supersede = self._exists(
            f"SELECT 1 FROM proposal WHERE item_id = ? AND status = 'applied' "  # noqa: S608
            f"AND (vocabulary != ? OR reading_id IS NULL OR reading_id NOT IN ({marks})) LIMIT 1",
            pass_ids,
        ) and not self._exists(
            f"SELECT 1 FROM proposal WHERE item_id = ? AND status = 'applied' "  # noqa: S608
            f"AND vocabulary = ? AND reading_id IN ({marks}) LIMIT 1",
            pass_ids,
        )
        for reading_id, text in sources:
            pieces = chunks(text)
            covered = pieces[-1][0] + len(pieces[-1][1]) if pieces else 0
            if covered < len(text) and CHUNKS_CUT not in self.notes:
                self.notes.append(CHUNKS_CUT)
            for n, (start, piece) in enumerate(pieces):
                if (reading_id, n) in done or not piece.strip():
                    continue
                outcome, proposal_id = self._chunk(
                    item, reading_id, n, start, piece, supersede, pass_ids
                )
                self.cycle.progress()
                if outcome in ("item_gone", "stale"):
                    raise _Gone
                if outcome == "applied":
                    supersede = False
                    self.cycle.proposals_applied += 1
                elif outcome == "rejected":
                    self.cycle.proposals_rejected += 1
                    row = self.holdings.execute(
                        "SELECT reason FROM proposal WHERE id = ?", (proposal_id,)
                    ).fetchone()
                    if row is not None and row["reason"]:
                        rejected.append(str(row["reason"]))
        if len(rejected) == 1:
            self.notes.append(REJECTED + rejected[0])
        elif rejected:
            self.notes.append(
                f"{len(rejected)} interpretations were rejected; the first: " + rejected[0]
            )
        self._set("done", reason="; ".join(self.notes) or None, attempts=0)

    def _chunk(
        self,
        item: Item,
        reading_id: str | None,
        n: int,
        start: int,
        piece: str,
        supersede: bool,
        pass_ids: frozenset[str],
    ) -> tuple[str, str]:
        proposal_id = str(uuid.uuid7())
        self._need("derive")
        try:
            p, reply = derive(
                self.or_,
                item_id=item.id,
                digest=item.artifact_digest,
                text=piece,
                captured_at=item.captured_at,
                chunk=n,
            )
        except BadProposal as bad:
            outcome = record_bad_proposal(
                self.holdings,
                self.audit,
                proposal_id=proposal_id,
                item_id=item.id,
                reading_id=reading_id,
                chunk=n,
                bad=bad,
                state_version=self.version,
            )
            return outcome, proposal_id
        except ModelError as e:
            if e.risk_quotes:  # before anything else is done with the error (FR-16.8)
                record_risk(self.holdings, self.audit, item_id=item.id, risk_quotes=e.risk_quotes)
            raise
        outcome = apply_proposal(
            self.holdings,
            self.audit,
            proposal_id=proposal_id,
            item_id=item.id,
            reading_id=reading_id,
            chunk=n,
            p=p,
            reply=reply,
            source=piece,
            offset=start,
            supersede_before=supersede,
            keep_reading_ids=pass_ids,
            state_version=self.version,
        )
        return outcome, proposal_id

    # --- outcomes (the table at the top) ---------------------------------------------------

    def _settle(self, e: Exception) -> str | None:
        if isinstance(e, NotReadable):
            self._set("nothing_to_read", reason=e.reason, attempts=0)
            return None
        if isinstance(e, ArtifactMissing | ArtifactDamaged):
            self._set("failed", reason=FILE_PROBLEM)
            return None
        if isinstance(e, ModelError):
            # A ModelError's text is a fixed sentence by construction, never reply text.
            kind, sentence = e.kind, str(e)
            if kind in _PAUSE_KINDS:
                if kind == "cap_reached" and self.s.cap_usd is not None:
                    spent = month_spent(self.ops, tz=self.cfg.timezone, now=self.now)
                    self.cycle.cap_block = (self.s.cap_usd, spent)
                # The item is as it was before it was taken: a pause counts no attempt.
                self._set(
                    "waiting",
                    reason=self.prior_reason,
                    attempts=self.prior_attempts,
                    next_try_at=self.prior_next,
                )
                return _pause_status(kind, self.s)
            if kind == "disabled":
                self._wait(f"{self.point} is switched off", for_settings=True)
            elif kind == "refused":
                own = not sentence.startswith(SENTENCES["refused"])
                self._wait(
                    sentence if own else f"the account does not allow model {self.model}",
                    for_settings=True,
                )
            elif kind == "bad_request" and sentence == AUDIO_UNREADABLE:
                # A later converter may read it (carry 5); no setting can (review M2).
                self._wait(AUDIO_UNREADABLE, for_settings=False)
            elif kind == "bad_request":
                self._set("failed", reason=sentence)
            else:
                self._retry(SENTENCES[kind], e.retry_after_s)
            return None
        _say(f"An item could not be interpreted ({type(e).__name__}); it is tried again later.")
        self._retry(UNEXPECTED, None)
        return None

    def _wait(self, reason: str, *, for_settings: bool) -> None:
        """Waiting a day with no attempt counted. `for_settings`: a setting may end the wait
        (a point switched off, a model refused), so saving the settings clears it (review M2)."""
        self._set(
            "waiting",
            reason=reason,
            attempts=self.prior_attempts,
            next_try_at=stamp(self.now + WAIT_A_DAY),
            for_settings=for_settings,
        )

    def _retry(self, reason: str, retry_after_s: float | None) -> None:
        row = self.holdings.execute(
            "SELECT attempts FROM interpret_state WHERE item_id = ?", (self.item_id,)
        ).fetchone()
        attempts = int(row["attempts"]) if row is not None else 1  # counted by `_claim`
        if attempts >= MAX_ATTEMPTS:
            self._set("failed", reason=reason, attempts=attempts)
            return
        wait = BACKOFF[min(attempts, len(BACKOFF)) - 1]
        if retry_after_s is not None:
            wait = max(wait, timedelta(seconds=retry_after_s))
        self._set("waiting", reason=reason, attempts=attempts, next_try_at=stamp(self.now + wait))

    def _set(
        self,
        status: str,
        *,
        reason: str | None,
        attempts: int | None = None,
        next_try_at: str | None = None,
        for_settings: bool = False,
    ) -> None:
        """The item's state, only if it is still at the version this job last read or wrote: a
        retracted item's row is gone with it, and a state the owner changed meanwhile (a
        reinterpret, a revert, a queue) is left as the owner left it (Task 9 review I1)."""
        with write_tx(self.holdings):
            done = self.holdings.execute(
                "UPDATE interpret_state SET status = ?, reason = ?, next_try_at = ?, "
                "attempts = coalesce(?, attempts), step = CASE WHEN ? THEN NULL ELSE step END, "
                "wait_for_settings = ?, version = version + 1, updated_at = ? "
                "WHERE item_id = ? AND version = ?",
                (
                    status,
                    reason,
                    next_try_at,
                    attempts,
                    status in _DONE_STATES,
                    int(for_settings),
                    stamp(datetime.now(UTC)),
                    self.item_id,
                    self.version,
                ),
            ).rowcount
        if done:
            self.version += 1


# --- the worker ------------------------------------------------------------------------------


def settle_in_flight(ops: sqlite3.Connection, now: datetime) -> int:
    """Calls a dead worker left 'in_flight' are marked 'interrupted'. They keep their estimate
    as their cost (it may have been billed, pre-flight F14), so the cap stays right."""
    with write_tx(ops):
        return ops.execute(
            "UPDATE model_call SET error_class = 'interrupted' "
            "WHERE error_class = 'in_flight' AND at < ?",
            (stamp(now - IN_FLIGHT_AGE),),
        ).rowcount


class Worker:
    """The worker's interpretation, one `cycle` per worker cycle (Task 7)."""

    def __init__(
        self,
        cfg: Config,
        holdings: sqlite3.Connection,
        artifacts: ArtifactStore,
        ops: sqlite3.Connection,
        audit: AuditLog,
        *,
        transport: Transport | None = None,
        secrets: Path = Path("/run/secrets"),
        between_items: Callable[[], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self.holdings = holdings
        self.artifacts = artifacts
        self.ops = ops
        self.audit = audit
        self.transport = transport
        self.secrets = secrets
        self.between_items = between_items  # the heartbeat, during a long cycle
        self.cap_block: tuple[float, float] | None = None
        # The catalog is fetched at start, daily, again 10 minutes after a failure, and at
        # once when a slot's key changes. Only a digest of a key is kept, in memory only.
        self._catalog_ok: dict[KeySlot, datetime] = {}
        self._catalog_tried: dict[KeySlot, datetime] = {}
        self._key_seen: dict[KeySlot, str | None] = {}
        self._calls_before = 0

    def cycle(self, stop: threading.Event) -> None:
        """Never raises: a failed cycle is reported in one line and tried again next cycle."""
        started = datetime.now(UTC)
        try:
            self._cycle(stop, started)
        except Exception as e:
            _say(
                f"The worker's interpretation cycle stopped early ({type(e).__name__}); "
                "trying again next cycle."
            )

    def _cycle(self, stop: threading.Event, started: datetime) -> None:
        settle_in_flight(self.ops, started)
        # The cycle's calls are those after this row: by row order, not by clock, so a clock
        # step (a VM resyncing its time) cannot drop a call from the run's cost.
        self._calls_before = int(
            self.ops.execute("SELECT coalesce(max(rowid), 0) FROM model_call").fetchone()[0]
        )
        try:
            s = load_settings(self.ops)
        except RuntimeError:  # fail closed: read nothing, say so (carry 3)
            self._record(started, SETTINGS_UNREADABLE, [FROM_DAMAGED], None)
            return
        except Exception:  # the ops store busy, say (review M4)
            self._record(started, SETTINGS_UNREADABLE, [SETTINGS_BUSY], None)
            return
        # Before any key, cap or catalog check (F10), with the word list over new items' text.
        mark_new(self.holdings, s, started, audit=self.audit)
        or_ = OpenRouter(
            self.cfg, self.ops, self.audit, s, transport=self.transport, secrets=self.secrets
        )
        c = Cycle(cap_block=self.cap_block, beat=self.between_items)
        try:
            self._refresh(or_, s, started)
            deadline = time.monotonic() + self.cfg.cycle_seconds
            while not stop.is_set():
                got = interpret_cycle(
                    self.cfg,
                    self.holdings,
                    self.artifacts,
                    self.ops,
                    self.audit,
                    or_,
                    s,
                    datetime.now(UTC),
                    cycle=c,
                )
                if got != "did_one" or time.monotonic() >= deadline:
                    break
                c.progress()
        finally:
            or_.close()
            self.cap_block = c.cap_block
        self._record(started, c.status or READY, self._problems(s), c)

    def _refresh(self, or_: OpenRouter, s: InterpretSettings, now: datetime) -> None:
        slots = sorted({s.points[p].key_slot for p in POINTS if s.points[p].enabled})
        for slot in slots:
            key = or_.key(slot)
            seen = None if key is None else hashlib.sha256(key.encode()).hexdigest()
            state = self.ops.execute(
                "SELECT state FROM key_status WHERE key_slot = ?", (slot,)
            ).fetchone()
            if state is not None and state["state"] != "ok":
                # A call refused the key, or ran out of credit, since the last refresh: ask
                # again on the short retry, not a day later (review M5).
                self._catalog_ok.pop(slot, None)
            ok_at, tried_at = self._catalog_ok.get(slot), self._catalog_tried.get(slot)
            due = (
                slot not in self._key_seen
                or self._key_seen[slot] != seen
                or (ok_at is not None and now - ok_at >= CATALOG_EVERY)
                or (ok_at is None and (tried_at is None or now - tried_at >= CATALOG_RETRY))
            )
            if not due:
                continue
            self._key_seen[slot], self._catalog_tried[slot] = seen, now
            try:
                refresh_catalog(self.ops, slot, or_)
            except Exception as e:
                _say(f"The list of allowed models could not be fetched ({type(e).__name__}).")
                continue
            row = self.ops.execute(
                "SELECT state FROM key_status WHERE key_slot = ?", (slot,)
            ).fetchone()
            if row is not None and row["state"] == "ok":
                self._catalog_ok[slot] = now
            else:
                self._catalog_ok.pop(slot, None)

    def _problems(self, s: InterpretSettings) -> list[str]:
        """Damaged settings and unusable keys, in plain sentences (carry 2)."""
        problems = list(s.damaged)
        for slot in sorted({s.points[p].key_slot for p in POINTS if s.points[p].enabled}):
            problem = key_problem(slot, self.secrets)
            if problem is not None:
                problems.append(problem)
        return problems

    def _record(self, started: datetime, status: str, problems: list[str], c: Cycle | None) -> None:
        """One run per cycle that did something; otherwise one only when the status changes
        (pre-flight F15). An idle cycle with nothing new writes only the heartbeat."""
        previous: tuple[Any, Any] = (READY, [])
        last = last_run(self.ops, "worker", "interpret")
        if last is not None and last["detail"]:
            try:
                detail = json.loads(last["detail"])
                previous = (detail.get("status", READY), detail.get("problems", []))
            except ValueError, AttributeError:
                pass
        if c is not None and c.items:
            cost = float(
                self.ops.execute(
                    "SELECT coalesce(sum(cost_usd), 0.0) FROM model_call "
                    "WHERE rowid > ? AND item_id IS NOT NULL",
                    (self._calls_before,),
                ).fetchone()[0]
            )
            with record_run(self.ops, "worker", "interpret", started=started) as run:
                run.result(
                    "ok",
                    items=c.items,
                    readings=c.readings,
                    proposals_applied=c.proposals_applied,
                    proposals_rejected=c.proposals_rejected,
                    cost_usd=round(cost, 6),
                    status=status,
                    problems=problems,
                )
                run.cost_usd = cost
        elif (status, problems) != previous:
            with record_run(self.ops, "worker", "interpret", started=started) as run:
                result: Literal["skipped", "nothing"] = "nothing" if status == READY else "skipped"
                run.result(result, reason=status, status=status, problems=problems)
