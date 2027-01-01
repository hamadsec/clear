"""The six kinds, assigned by an ordered list of rules in code (CON-5.2, FR-18.16).

Derive proposes attributes (who owes the move, a date someone else set, options, a gate); code
picks the kind. The rules are a tuple of plain functions, tried in order, and the first that
matches decides: the order is part of the specification, and the hand-written mutation test
(test_actions_rules.py) proves every rule and every place in the order changes a reviewed
expectation. Each verdict names its rule and the words it matched, so the owner can be told why
(FR-18.20, FR-20.6). No model output is ever a kind, a priority or a number (FR-18.9).
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from clear.actions import words

Kind = Literal["must_do", "good_for_me", "decide", "errand", "waiting_on", "just_know"]
Enters = Literal["external", "proposal", "waiting_gate", "wish", "no"]

KINDS: tuple[Kind, ...] = ("must_do", "good_for_me", "decide", "errand", "waiting_on", "just_know")
KIND_WORDS: dict[Kind, str] = {
    "must_do": "Must do",
    "good_for_me": "Good for me",
    "decide": "Decide",
    "errand": "Errand",
    "waiting_on": "Waiting on",
    "just_know": "Just know",
}
# Each rule in words, for "why" (FR-20.18: words, not codes).
RULE_WORDS: dict[str, str] = {
    "gated": "it waits for something to happen first",
    "just_know": "a date with nothing for you to do",
    "waiting_on": "someone else owes the next move",
    "decide": "a choice to make",
    "must_do": "a due date and a consequence",
    "errand": "a short errand",
    "good_for_me": "your own step with a day to start",
    "wish": "your own wish with no day to start",
    "fallback": "the kind that keeps asking, as nothing else fits",
}
# What a Must do shows when its item says nothing of a consequence (plan addition 3).
NO_CONSEQUENCE = "the item does not say"


@dataclass(frozen=True)
class Evidence:
    """Built by the gate from one proposed action and its item's current facts."""

    quote: str
    action: str | None
    trigger: str | None
    trigger_on: str | None
    due_on: str | None
    consequence: str | None
    owed_by: str
    other_party: str | None
    set_by_other: bool
    gated: bool
    options: tuple[str, ...]
    language: str | None
    ends_on: str | None = None  # a period's last day


@dataclass(frozen=True)
class Verdict:
    """`kind` None: not promoted. `enters`: 'external' (a date someone else set, subject to
    `external`), 'proposal', 'waiting_gate', 'wish', or 'no' (nothing to record)."""

    kind: Kind | None
    rule: str
    words: tuple[str, ...]
    enters: Enters


Rule = Callable[[Evidence], Verdict | None]


def _promoted(kind: Kind, rule: str, found: tuple[str, ...], e: Evidence) -> Verdict:
    # Only a dated obligation someone else set may enter on its own (FR-18.3).
    outside = kind in ("must_do", "just_know") and e.set_by_other
    return Verdict(kind, rule, found, "external" if outside else "proposal")


def _texts(e: Evidence) -> tuple[str | None, ...]:
    return (e.quote, e.action, e.trigger)


def _gated(e: Evidence) -> Verdict | None:
    found = words.found(words.GATED, *_texts(e))
    if e.gated or found:
        return Verdict(None, "gated", found, "waiting_gate")
    return None


def _just_know(e: Evidence) -> Verdict | None:
    if e.action is None and e.due_on is not None:  # it arrives on its own (FR-18.14)
        return _promoted("just_know", "just_know", (e.quote,), e)
    return None


def _waiting_on(e: Evidence) -> Verdict | None:
    if e.owed_by == "other":  # who: other_party; since: the item's capture (FR-18.13)
        return _promoted("waiting_on", "waiting_on", tuple(w for w in (e.other_party,) if w), e)
    return None


def _decide(e: Evidence) -> Verdict | None:
    if len(e.options) >= 2:
        return _promoted("decide", "decide", e.options, e)
    found = words.found(words.DECIDE, *_texts(e))
    return _promoted("decide", "decide", found, e) if found else None


def _must_do(e: Evidence) -> Verdict | None:
    if e.due_on is not None and e.consequence is not None:
        return _promoted("must_do", "must_do", (e.consequence,), e)
    return None


def _errand(e: Evidence) -> Verdict | None:
    found = words.found(words.ERRAND, *_texts(e))
    return _promoted("errand", "errand", found, e) if found else None


def _good_for_me(e: Evidence) -> Verdict | None:
    if e.owed_by == "me" and e.due_on is None and e.trigger_on is not None:
        return _promoted("good_for_me", "good_for_me", tuple(w for w in (e.trigger,) if w), e)
    return None


def _wish(e: Evidence) -> Verdict | None:
    """FR-18.11: the owner's own step with no due date and no day to start is not promoted;
    it stays visible on its item. "No trigger_on" is carried by the order (good_for_me comes
    first), so that swapping the two changes an outcome; a wish with nothing to do at all is
    nothing to record."""
    if e.owed_by == "me" and e.due_on is None and not words.found(words.ERRAND, *_texts(e)):
        return Verdict(None, "wish", (), "wish" if e.action is not None else "no")
    return None


def _fallback(e: Evidence) -> Verdict | None:
    """FR-18.19, plan addition 3: no evidence falls back to the kind that keeps asking; a dated
    one is a Must do shown with NO_CONSEQUENCE."""
    if e.due_on is not None:
        return _promoted("must_do", "fallback", (), e)
    return _promoted("errand", "fallback", (), e)


RULES: tuple[tuple[str, Rule], ...] = (
    ("gated", _gated),
    ("just_know", _just_know),
    ("waiting_on", _waiting_on),
    ("decide", _decide),
    ("must_do", _must_do),
    ("errand", _errand),
    ("good_for_me", _good_for_me),
    ("wish", _wish),
    ("fallback", _fallback),
)


def classify(e: Evidence, *, rules: tuple[tuple[str, Rule], ...] = RULES) -> Verdict:
    """The first rule that matches. `rules` is for the mutation test only."""
    for _, rule in rules:
        if (v := rule(e)) is not None:
            return v
    return Verdict(None, "none", (), "no")


def underlying_kind(e: Evidence) -> Kind:
    """The kind an action not promoted would have: for a gated one, what the rest of the rules
    say once it can start; for a wish, Good for me (FR-18.11)."""
    v = classify(e, rules=RULES[1:])
    return v.kind if v.kind is not None else "good_for_me"


def external(
    e: Evidence,
    v: Verdict,
    *,
    instruction_flag: bool,
    date_fact_backed: bool,
    first_seen: str,
) -> bool:
    """Whether the action enters the action space on its own (FR-18.3, plan addition 4): a Must
    do or Just know whose date someone else set, backed by a date fact of its item, from an item
    with no instruction-attempt flag (Review Focus 3), whose last day (`ends_on`, else
    `due_on`) is on or after `first_seen`, the local day the gate first saw it (review I3: an
    old bill is not Late the moment it is read). Anything else waits for the owner."""
    last = e.ends_on or e.due_on
    return (
        v.enters == "external"
        and v.kind in ("must_do", "just_know")
        and e.set_by_other
        and date_fact_backed
        and not instruction_flag
        and last is not None
        and last >= first_seen
    )
