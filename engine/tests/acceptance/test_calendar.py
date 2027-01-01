"""The calendar's data through contract v1 (Phase 5 Task 4; the owner asked for it on
2027-01-01): dated actions per local day for a month, a late mark per day, no counts. The
screen comes in Phase 6. Every text here is made up (FR-21.10).
"""

from dataclasses import replace
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient

from clear.db import write_tx
from tests.acceptance.conftest import Seed
from tests.acceptance.test_actions import action_of, bill, decide, errand
from tests.unit.actions_helpers import act, date_fact

JANUARY = {"from": "2027-01-01", "to": "2027-01-31"}


def works(seed: Seed) -> str:
    """Someone else's dated period with nothing for the owner to do: a Just know."""
    return seed.g.note(
        "Putkiremontti 10.1.2027 - 12.1.2027, vesi poikki.",
        date_fact("10.1.2027", "2027-01-10"),
        date_fact("12.1.2027", "2027-01-12"),
        act("Putkiremontti 10.1.2027 - 12.1.2027", action=None, due_on="2027-01-10",
            ends_on="2027-01-12", set_by_other=True, language="fi"),
    )  # fmt: skip


def month(client: TestClient, **params: str) -> Any:
    r = client.get("/v1/calendar", params=params or JANUARY)
    assert r.status_code == 200, r.text
    return r.json()


def test_calendar_marks_late_days_and_lists_actions_per_day(client: TestClient, seed: Seed) -> None:
    late = bill(seed, 1, date(2027, 1, 3))
    seed.cycle(date(2027, 1, 2))  # seen before its day: it entered on its own (review I3)
    soon = bill(seed, 2, date(2027, 1, 7))
    also = bill(seed, 3, date(2027, 1, 7))
    bill(seed, 4, date(2027, 2, 3))  # another month
    seed.cycle()
    cal = month(client)
    assert (cal["first"], cal["last"], cal["today"]) == ("2027-01-01", "2027-01-31", "2027-01-05")
    assert [(d["date"], d["late"]) for d in cal["days"]] == [
        ("2027-01-03", True),
        ("2027-01-07", False),
    ]
    assert [a["item"]["id"] for a in cal["days"][0]["actions"]] == [late]
    assert sorted(a["item"]["id"] for a in cal["days"][1]["actions"]) == sorted([soon, also])
    # No counts: a day holds its actions, never a number of them.
    assert set(cal["days"][0]) == {"date", "late", "actions"}
    assert set(cal) == {"first", "last", "today", "days", "undated"}


def test_calendar_is_in_the_configured_zone_and_defaults_to_this_month(
    client: TestClient, seed: Seed
) -> None:
    bill(seed, 1, date(2027, 2, 3))
    seed.cycle()
    seed.at(date(2027, 1, 31), hour=23)  # 23:00 UTC: already 1 February in Helsinki
    app = client.app
    app.state.cfg = replace(app.state.cfg, timezone="Europe/Helsinki")  # type: ignore[attr-defined]
    cal = client.get("/v1/calendar").json()
    assert (cal["first"], cal["last"], cal["today"]) == ("2027-02-01", "2027-02-28", "2027-02-01")
    assert [d["date"] for d in cal["days"]] == ["2027-02-03"]
    assert client.get("/v1/today").json()["actions"][0]["due_on"] == "2027-02-03"


def test_calendar_includes_just_know_and_excludes_withheld(client: TestClient, seed: Seed) -> None:
    period = works(seed)
    done = bill(seed, 1, date(2027, 1, 20))
    risky = bill(seed, 2, date(2027, 1, 21))
    seed.cycle()
    assert decide(client, action_of(seed, done)["id"], "done").status_code == 200
    with write_tx(seed.g.conn):
        seed.g.conn.execute(
            "INSERT INTO item_flag (item_id, kind, source, at) "
            "VALUES (?, 'risk', 'word_list', '2027-01-05T09:00:00Z')",
            (risky,),
        )
    seed.cycle()
    assert action_of(seed, risky)["state"] == "withheld"
    cal = month(client)
    assert [d["date"] for d in cal["days"]] == ["2027-01-10", "2027-01-11", "2027-01-12"]
    assert {a["item"]["id"] for d in cal["days"] for a in d["actions"]} == {period}
    just = cal["days"][0]["actions"][0]
    assert (just["kind_words"], just["late"]) == ("Just know", False)
    seed.at(date(2027, 1, 11))
    during = month(client)
    assert during["days"][1]["actions"][0]["under_way"] is True


def test_fr_20_12_calendar_says_where_undated_actions_are(client: TestClient, seed: Seed) -> None:
    bill(seed, 1, date(2027, 1, 7))
    seed.cycle()
    assert month(client)["undated"] is None
    errand(seed)
    seed.cycle()
    assert month(client)["undated"] == (
        "Actions with no date are on Today and in Actions, not here."
    )


@pytest.mark.parametrize(
    ("start", "end"),
    [("2027-01-01", "2027-03-05"), ("2027-01-31", "2027-01-01"), ("2027-01-01", "soon")],
)
def test_calendar_refuses_a_period_over_62_days_or_backwards(
    client: TestClient, start: str, end: str
) -> None:
    r = client.get("/v1/calendar", params={"from": start, "to": end})
    assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_request")
    most = client.get("/v1/calendar", params={"from": "2027-01-01", "to": "2027-03-03"})
    assert most.status_code == 200  # 62 days
