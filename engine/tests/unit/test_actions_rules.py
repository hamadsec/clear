"""The six kinds, assigned by ordered rules in code (Phase 5 Task 3, FR-18.16).

A made-up corpus in English, Finnish and Urdu holds the evidence the gate builds and the kind a
person reviewed. The mutation test is written by hand (plan addition 9): deleting any rule, or
swapping any two neighbours, must change at least one expectation. Every text is made up
(FR-21.10).
"""

import dataclasses
import json
import re
from pathlib import Path
from typing import Any

import pytest

from clear.actions import rules
from clear.actions.rules import (
    KIND_WORDS,
    RULE_WORDS,
    RULES,
    Evidence,
    Verdict,
    classify,
    external,
)

CORPUS = Path(__file__).resolve().parents[1] / "corpus" / "actions"
DEFAULTS: dict[str, Any] = {
    "action": None,
    "trigger": None,
    "trigger_on": None,
    "due_on": None,
    "consequence": None,
    "owed_by": "me",
    "other_party": None,
    "set_by_other": False,
    "gated": False,
    "options": [],
    "language": "en",
}


def action_corpus() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for path in sorted(CORPUS.glob("*.json")):
        cases.extend(json.loads(path.read_text(encoding="utf-8"))["cases"])
    return cases


def evidence(case: dict[str, Any]) -> Evidence:
    fields = DEFAULTS | case["evidence"]
    return Evidence(**{**fields, "options": tuple(fields["options"])})


def outcome(v: Verdict) -> tuple[str | None, str, str]:
    return v.kind, v.rule, v.enters


CASES = action_corpus()


def test_corpus_is_big_enough_and_covers_every_rule_three_times() -> None:
    assert len(CASES) >= 40
    languages = {evidence(c).language for c in CASES}
    assert {"en", "fi", "ur"} <= languages
    for rule_id, _ in RULES:
        assert sum(c["expect"]["rule"] == rule_id for c in CASES) >= 3, rule_id
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_fr_18_16_corpus_kinds_match_reviewed_expectations(case: dict[str, Any]) -> None:
    got = classify(evidence(case))
    want = case["expect"]
    assert outcome(got) == (want["kind"], want["rule"], want["enters"])


def test_fr_18_16_the_rules_are_in_the_specified_order() -> None:
    assert [r for r, _ in RULES] == [
        "gated",
        "just_know",
        "waiting_on",
        "decide",
        "must_do",
        "errand",
        "good_for_me",
        "wish",
        "fallback",
    ]


def test_fr_18_16_each_rule_is_needed_and_the_order_matters() -> None:
    """Hand-written mutation testing (plan addition 9): each mutant rule set must change at
    least one reviewed expectation, or the rule (or its place) is not pinned by the corpus."""
    expected = [outcome(classify(evidence(c))) for c in CASES]
    survivors: list[str] = []
    mutants: list[tuple[str, tuple[tuple[str, rules.Rule], ...]]] = []
    for i, (name, _) in enumerate(RULES):
        mutants.append((f"without {name}", RULES[:i] + RULES[i + 1 :]))
    for i in range(len(RULES) - 1):
        swapped = list(RULES)
        swapped[i], swapped[i + 1] = swapped[i + 1], swapped[i]
        mutants.append((f"{RULES[i][0]} after {RULES[i + 1][0]}", tuple(swapped)))
    for label, mutant in mutants:
        got = [outcome(classify(evidence(c), rules=mutant)) for c in CASES]
        if got == expected:
            survivors.append(label)
    assert len(mutants) == 2 * len(RULES) - 1
    assert survivors == []


def test_no_rule_matching_is_never_silently_a_kind() -> None:
    e = evidence({"evidence": {"quote": "made-up"}})
    assert outcome(classify(e, rules=())) == (None, "none", "no")


def test_fr_18_20_a_verdict_names_its_rule_and_words() -> None:
    bill = evidence(
        {
            "evidence": {
                "quote": "Sähkölasku, eräpäivä 15.1.2027, muistutusmaksu 5 €",
                "action": "maksa sähkölasku",
                "due_on": "2027-01-15",
                "consequence": "muistutusmaksu 5 €",
            }
        }
    )
    v = classify(bill)
    assert v.rule == "must_do" and "muistutusmaksu 5 €" in v.words
    gated = classify(evidence({"evidence": {"quote": "Sitten kun pankki vastaa, soita"}}))
    assert gated.rule == "gated" and "sitten kun" in gated.words
    decide = classify(evidence({"evidence": {"quote": "Pick one", "options": ["a", "b"]}}))
    assert decide.words == ("a", "b")
    assert set(RULE_WORDS) == {r for r, _ in RULES}
    assert KIND_WORDS == {
        "must_do": "Must do",
        "good_for_me": "Good for me",
        "decide": "Decide",
        "errand": "Errand",
        "waiting_on": "Waiting on",
        "just_know": "Just know",
    }


def test_words_match_at_the_start_of_a_word_only() -> None:
    # "kun" inside another word is not the gate word; a run of spaces is one space.
    assert classify(evidence({"evidence": {"quote": "Takun   hinta"}})).rule != "gated"
    assert classify(evidence({"evidence": {"quote": "Osta  KUN  tulet"}})).rule == "gated"
    # NFKC and case: a full-width "ＣＡＬＬ" is "call".
    assert classify(evidence({"evidence": {"quote": "ＣＡＬＬ the bank"}})).rule == "errand"


@pytest.mark.parametrize(
    ("kind", "set_by_other", "flag", "backed", "enters"),
    [
        ("must_do", True, False, True, True),
        ("just_know", True, False, True, True),
        ("must_do", True, True, True, False),  # Review Focus 3: a flagged item never
        ("must_do", True, False, False, False),  # no date fact behind the due date
        ("must_do", False, False, True, False),  # the owner's own deadline: a proposal
        ("errand", True, False, True, False),
    ],
)
def test_fr_18_3_external_needs_someone_elses_backed_date_and_no_flag(
    kind: str, set_by_other: bool, flag: bool, backed: bool, enters: bool
) -> None:
    e = evidence(
        {"evidence": {"quote": "made-up", "set_by_other": set_by_other, "due_on": "2027-01-05"}}
    )
    v = Verdict(
        kind=kind,  # type: ignore[arg-type]
        rule=kind,
        words=(),
        enters="external" if set_by_other and kind != "errand" else "proposal",
    )
    assert (
        external(e, v, instruction_flag=flag, date_fact_backed=backed, first_seen="2027-01-05")
        is enters
    )
    past = external(e, v, instruction_flag=flag, date_fact_backed=backed, first_seen="2027-01-06")
    assert past is False  # review I3: a last day before the first sight never enters alone


def test_fr_18_9_no_priority_anywhere() -> None:
    """No column or field named for a priority, a score or a rank (FR-18.9)."""
    bad = re.compile(r"priority|score|rank", re.IGNORECASE)
    fields = [f.name for f in dataclasses.fields(Evidence)]
    fields += [f.name for f in dataclasses.fields(Verdict)]
    from clear.actions import gate, store

    for cls in (gate.GateReport, store.ActionView, store.TodayView, store.CalendarView):
        fields += [f.name for f in dataclasses.fields(cls)]
    assert not [f for f in fields if bad.search(f)]
    sql = (
        Path(rules.__file__).resolve().parents[1] / "migrations" / "base" / "0007_actions.sql"
    ).read_text(encoding="utf-8")
    columns = re.findall(r"\b([a-z_]+) (?:TEXT|INTEGER|REAL)\b", sql)
    assert "kind_override" in columns and not [c for c in columns if bad.search(c)]
