"""Ask, on the worker's side (Phase 4 Task 3, Architecture 6.6): a question gets back passage ids,
never written text. The api cuts the quotes from base itself.

For a question, in order: (1) the index status; while the words are still catching up, Clear
never says "holds nothing" (Review Focus 5). (2) The question is embedded (point `embed`); a
model error makes the answer `unavailable`, with a plain reason. (3) The working set: word and
meaning ranks within the permitted layers and the period, fused, risk-flagged items left out,
the best ASK_EXCERPTS passages re-cut from base. (4) Point `choose` picks the excerpts that
answer. (5) When it picks none, or the working set had fewer than WIDEN_BELOW excerpts, (3) and
(4) again over every item. (6) Still none: `nothing`. One `ask_record` row per question, holding
counts, the tier, the layers, the cost and the outcome: never the question (NFR-5.3).

The summary (only on request) re-cuts the passages the answer gave, refuses any that is no
longer current, and is shown only if `check.summary_problem` finds nothing in it the quotes do
not hold. It is never stored.

This module runs in the worker. It reads holdings and index.db; the locked store is not mounted
there, and nothing here names it.
"""

import json
import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from clear.db import write_tx
from clear.interpret import points
from clear.interpret.openrouter import SENTENCES, ModelError, OpenRouter
from clear.interpret.settings import InterpretSettings
from clear.search import indexer, vectors
from clear.search.check import summary_problem
from clear.search.passages import ASK_EXCERPTS, PassageRef, checked, passage_refs
from clear.search.words import INDEXED_LAYERS, search_index

KNN_K = 100
FUSE_K = 60
WIDEN_BELOW = 5
# One deadline per request (review M6): the server sets it at time.monotonic() plus this, five
# seconds inside the api's ASK_TIMEOUT_S (30, search/client.py). Once it has passed, the
# second-tier `choose` is not sent, so the worker stops spending after the api has given up.
ASK_SOFT_DEADLINE_S = 25
ALL_LAYERS: frozenset[str] = frozenset(INDEXED_LAYERS)

# Exact copy (FR-6.3, Review Focus 5, Architecture 6.6).
NOTHING = "Clear holds nothing that answers this."
CATCHING_UP = "Search is still catching up; try again in a few minutes"
CHANGED = "a quote changed since the answer; ask again"
WITHHELD = "The summary was withheld because it contained something the quotes do not support."
TOO_SLOW = "Ask took too long; try again"
NO_LAYER = "Ask is off: no layer may be sent to a model (see the interpretation settings)"
MODEL_CHANGED_ASK = (
    "Found by words only: the meaning entries were made by another embedding model; "
    "run index rebuild to make them again"
)


@dataclass(frozen=True)
class SummaryResult:
    text: str | None
    withheld_reason: str | None


@dataclass(frozen=True)
class Unavailable:
    reason: str  # a plain sentence: worker unreachable, busy, timed out, refused, paused


@dataclass(frozen=True)
class Scope:
    layers: frozenset[str]
    date_from: str | None  # UTC stamps; items captured in [date_from, date_to)
    date_to: str | None


@dataclass(frozen=True)
class AskResult:
    outcome: str  # answered | nothing | unavailable | catching_up
    reason: str | None
    tier: str | None  # working | all; recorded, never narrated (FR-11.8)
    passage_ids: tuple[int, ...]


def fuse(*ranked: list[int], k: int = FUSE_K, key: Callable[[int], Any] | None = None) -> list[int]:
    """Reciprocal rank fusion: each id scores the sum of 1 / (k + rank) over the lists it is in
    (a repeat within one list counts once); best first, ties by `key(id)`, or by the lower
    passage id when no key is given."""
    scores: dict[int, float] = {}
    for lst in ranked:
        for rank, pid in enumerate(dict.fromkeys(lst), start=1):
            scores[pid] = scores.get(pid, 0.0) + 1.0 / (k + rank)
    tie: Callable[[int], Any] = key or (lambda p: p)
    return sorted(scores, key=lambda p: (-scores[p], tie(p)))


def _place(ref: PassageRef | None) -> tuple[str, str, str, int]:
    """A passage's place, stable across a rebuild: its item, source, reading and offset. Ties
    go by it, never by the row id, which a rebuild gives out again (Task 6, FR-13.2)."""
    if ref is None:
        return ("\uffff", "", "", 0)  # gone from the index: last, and dropped below anyway
    return (ref.item_id, ref.source, ref.reading_id or "", ref.start)


def unavailable_reason(e: ModelError, *, cap_usd: float | None) -> str:
    """Why Ask has no answer, in the plain words of the worker's status (Phase 3)."""
    if e.kind == "cap_reached":
        if cap_usd is None:
            return "Ask is paused: no monthly limit is set"
        return "Ask is paused: the monthly limit is reached"
    if e.kind == "no_key":
        return "Ask is off: there is no key for it"
    if e.kind == "key_invalid":
        return "Ask is paused: OpenRouter did not accept the key; check it"
    if e.kind == "out_of_credit":
        return "Ask is paused: the OpenRouter account is out of credit"
    if e.kind == "disabled":
        return "Ask is off: its model point is switched off"
    if e.kind == "not_json":
        return points.UNCHECKED
    return f"Ask could not get an answer just now: {SENTENCES[e.kind]}"


# --- one tier ----------------------------------------------------------------------------------


@dataclass
class _Tally:
    candidates: int = 0
    sent: int = 0
    chosen: int = 0
    tier: str | None = None


def _excerpts(
    holdings: sqlite3.Connection,
    index: sqlite3.Connection,
    question: str,
    qvec: list[float] | None,
    layers: frozenset[str],
    scope: Scope,
    *,
    live_only: bool,
    leave_out: set[int],
) -> tuple[int, list[tuple[int, str]]]:
    """(candidates, [(passage id, text)]): word and meaning ranks fused, then the best
    ASK_EXCERPTS passages that are current in base, permitted and carry no sign of risk."""
    words = [
        h.passage_id
        for h in search_index(
            index, question, layers=layers, live_only=live_only, limit=KNN_K, any_word=True
        )
        if h.passage_id is not None
    ]
    hits: list[tuple[int, float]] = []
    if qvec is not None:
        hits = vectors.nearest(index, qvec, layers=layers, live_only=live_only, k=KNN_K)
    refs = passage_refs(index, [*words, *(pid for pid, _ in hits)])
    near = [pid for pid, _ in sorted(hits, key=lambda h: (h[1], _place(refs.get(h[0]))))]
    fused = [
        pid for pid in fuse(words, near, key=lambda p: _place(refs.get(p))) if pid not in leave_out
    ]
    out: list[tuple[int, str]] = []
    for pid in fused:
        ref = refs.get(pid)
        if ref is None or ref.risk:
            continue
        got = checked(
            holdings, ref, layers=layers, date_from=scope.date_from, date_to=scope.date_to
        )
        if got is not None:
            out.append((pid, got.text))
            if len(out) == ASK_EXCERPTS:
                break
    return len(fused), out


def _meaning_usable(index: sqlite3.Connection, s: InterpretSettings) -> tuple[bool, bool]:
    """(search by meaning, the entries are another model's)."""
    ps = s.points["embed"]
    if not ps.enabled or not vectors.has_table(index):
        return False, False
    if indexer.model_mismatch(index, ps.model):
        return False, True
    has = index.execute("SELECT 1 FROM passage WHERE vector = 'done' LIMIT 1").fetchone()
    return has is not None, False


def _ask(
    holdings: sqlite3.Connection,
    index: sqlite3.Connection,
    or_: OpenRouter,
    s: InterpretSettings,
    question: str,
    scope: Scope,
    layers: frozenset[str],
    tally: _Tally,
    deadline: float,
) -> AskResult:
    if not layers:
        return AskResult("unavailable", NO_LAYER, None, ())
    status = indexer.index_status(index, holdings)
    catching = status.state == "catching_up" and status.reason == indexer.CATCHING_UP_WORDS
    use_meaning, other_model = _meaning_usable(index, s)
    qvec: list[float] | None = None
    if use_meaning:
        try:
            (qvec,) = points.embed(or_, texts=[question])
        except ModelError as e:
            return AskResult("unavailable", unavailable_reason(e, cap_usd=s.cap_usd), None, ())
    answered: list[int] = []
    sent: set[int] = set()
    for tier, live_only in (("working", True), ("all", False)):
        if tier == "all" and time.monotonic() >= deadline:
            return AskResult("unavailable", TOO_SLOW, tally.tier, ())
        candidates, excerpts = _excerpts(
            holdings, index, question, qvec, layers, scope, live_only=live_only, leave_out=sent
        )
        tally.candidates += candidates
        if tier == "working" and catching and not excerpts:
            tally.tier = tier
            return AskResult("catching_up", CATCHING_UP, tier, ())
        if excerpts:
            # The tier recorded is the widest that sent excerpts (FR-11.8: recorded, not said).
            tally.tier = tier
            tally.sent += len(excerpts)
            sent |= {pid for pid, _ in excerpts}
            try:
                chosen = points.choose(or_, question=question, excerpts=[t for _, t in excerpts])
            except ModelError as e:
                reason = unavailable_reason(e, cap_usd=s.cap_usd)
                return AskResult("unavailable", reason, tier, ())
            answered += [excerpts[i][0] for i in chosen]
        if tier == "working" and answered and len(excerpts) >= WIDEN_BELOW:
            break  # the working set answered from enough excerpts: no need to widen
    tally.tier = tally.tier or "all"  # nothing anywhere: every item was looked at
    tally.chosen = len(answered)
    if answered:
        note = MODEL_CHANGED_ASK if other_model else None
        return AskResult("answered", note, tally.tier, tuple(answered))
    if catching:
        return AskResult("catching_up", CATCHING_UP, tally.tier, ())
    return AskResult("nothing", NOTHING, tally.tier, ())


def _cost_since(ops: sqlite3.Connection, after: int) -> float:
    """The cost of this question's calls: choose and question embeddings (no item) since."""
    return float(
        ops.execute(
            "SELECT coalesce(sum(cost_usd), 0.0) FROM model_call WHERE rowid > ? AND "
            "(point = 'choose' OR (point = 'embed' AND item_id IS NULL))",
            (after,),
        ).fetchone()[0]
    )


def _record(
    ops: sqlite3.Connection,
    *,
    kind: str,
    outcome: str,
    reason: str | None,
    tier: str | None,
    layers: frozenset[str],
    tally: _Tally,
    calls_before: int,
    started: float,
) -> None:
    """One ask_record row: counts, tier, layers, cost and outcome; never the question."""
    with write_tx(ops):
        ops.execute(
            "INSERT INTO ask_record (id, at, kind, outcome, reason, tier, layers, candidates, "
            "sent, chosen, cost_usd, seconds) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(uuid.uuid7()),
                datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                kind,
                outcome,
                reason,
                tier,
                json.dumps(sorted(layers)),
                tally.candidates,
                tally.sent,
                tally.chosen,
                round(_cost_since(ops, calls_before), 6),
                round(time.monotonic() - started, 3),
            ),
        )


def _last_call(ops: sqlite3.Connection) -> int:
    return int(ops.execute("SELECT coalesce(max(rowid), 0) FROM model_call").fetchone()[0])


def ask(
    holdings: sqlite3.Connection,
    index: sqlite3.Connection,
    ops: sqlite3.Connection,
    or_: OpenRouter,
    s: InterpretSettings,
    question: str,
    scope: Scope,
    *,
    deadline: float,
) -> AskResult:
    """Passage ids that answer the question, working set first; see the module's docstring.

    `deadline` is a `time.monotonic()` value: past it, the second tier is skipped and the
    answer is `unavailable` (TOO_SLOW)."""
    started, calls_before = time.monotonic(), _last_call(ops)
    layers = frozenset(scope.layers) & frozenset(s.layers) & ALL_LAYERS
    tally = _Tally()
    result = _ask(holdings, index, or_, s, question, scope, layers, tally, deadline)
    _record(
        ops,
        kind="ask",
        outcome=result.outcome,
        reason=result.reason if result.outcome != "answered" else None,
        tier=result.tier,
        layers=layers,
        tally=tally,
        calls_before=calls_before,
        started=started,
    )
    return result


def summarise_passages(
    holdings: sqlite3.Connection,
    index: sqlite3.Connection,
    ops: sqlite3.Connection,
    or_: OpenRouter,
    s: InterpretSettings,
    question: str,
    passage_ids: list[int],
    scope: Scope,
) -> SummaryResult | Unavailable:
    """A summary of the given passages, or why there is none. Every passage is re-cut from base
    and must be current, permitted, unlocked and free of any sign of risk, or the whole request
    is refused (`Unavailable(CHANGED)`). The summary is shown only if the check passes."""
    started, calls_before = time.monotonic(), _last_call(ops)
    layers = frozenset(scope.layers) & frozenset(s.layers) & ALL_LAYERS
    ids = list(dict.fromkeys(passage_ids))
    tally = _Tally(candidates=len(ids))
    outcome: str = "unavailable"
    reason: str | None = CHANGED
    result: SummaryResult | Unavailable = Unavailable(CHANGED)
    refs = passage_refs(index, ids)
    texts: list[str] = []
    for pid in ids:
        ref = refs.get(pid)
        got = (
            None
            if ref is None or ref.risk
            else checked(
                holdings, ref, layers=layers, date_from=scope.date_from, date_to=scope.date_to
            )
        )
        if got is None:
            texts = []
            break
        texts.append(got.text)
    if texts:
        tally.sent = len(texts)
        try:
            out = points.summarise(or_, question=question, excerpts=texts)
        except ModelError as e:
            reason = unavailable_reason(e, cap_usd=s.cap_usd)
            result = Unavailable(reason)
        else:
            cited = out.cited
            problem: str | None
            if len(set(cited)) != len(cited) or any(not 0 <= i < len(texts) for i in cited):
                problem = points.UNCHECKED
            else:
                problem = summary_problem(out.text, [texts[i] for i in cited])
            tally.chosen = len(cited)
            if problem is None:
                outcome, reason, result = "answered", None, SummaryResult(out.text, None)
            else:
                outcome, reason, result = "withheld", problem, SummaryResult(None, WITHHELD)
    _record(
        ops,
        kind="summary",
        outcome=outcome,
        reason=reason,
        tier=None,
        layers=layers,
        tally=tally,
        calls_before=calls_before,
        started=started,
    )
    return result
