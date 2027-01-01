"""Today, the one-at-a-time work-through, actions by kind and the owner's decisions, through
contract v1 (Phase 5 Task 4). Actions are written as the worker writes them: a derive/2
proposal, then the gate. Every text here is made up (FR-21.10).
"""

import json
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from fastapi.testclient import TestClient

from clear.actions.rules import KIND_WORDS
from clear.api.app import create_app
from clear.config import Config
from clear.db import write_tx
from tests.acceptance.conftest import Seed
from tests.unit.actions_helpers import ERRAND, PASSPORT, WAITING, act, date_fact

NOTICE = date(2027, 1, 7)  # within the three days after TODAY (Tuesday 5 January 2027)
FAR = date(2027, 1, 20)


def bill(seed: Seed, n: int, due: date, **kw: Any) -> str:
    """A made-up bill someone else dated, backed by a date fact: enters open on its own."""
    day = f"{due.day}.{due.month}.{due.year}"
    quote = f"Lasku {n}, eräpäivä {day}"
    return seed.g.note(
        f"{quote}, muistutusmaksu 5 €.",
        date_fact(day, due.isoformat()),
        act(
            quote,
            action=f"maksa lasku {n}",
            due_on=due.isoformat(),
            consequence="muistutusmaksu 5 €",
            set_by_other=True,
            language="fi",
        )
        | kw,
    )


def passport(seed: Seed) -> str:
    """The owner's own dated step: a proposal until the owner accepts it."""
    return seed.g.note(
        PASSPORT,
        act("Renew the passport by 1.3.2027", action="renew it", due_on="2027-03-01",
            consequence="the trip is off"),
    )  # fmt: skip


def errand(seed: Seed) -> str:
    return seed.g.note(ERRAND, act("Buy milk and eggs", action="buy milk and eggs"))


def waiting(seed: Seed) -> str:
    return seed.g.note(
        WAITING,
        act("Anna will send the contract", action=None, owed_by="other", other_party="Anna"),
    )


def action_of(seed: Seed, item_id: str) -> dict[str, Any]:
    return dict(seed.g.one(item_id))


def decide(client: TestClient, action_id: str, op: str, **kw: Any) -> Any:
    version = client.get(f"/v1/actions/{action_id}").json()["version"]
    return client.post(
        f"/v1/actions/{action_id}/decision", json={"op": op, "version": version} | kw
    )


def ids(body: dict[str, Any]) -> list[str]:
    return [a["id"] for a in body["actions"]]


def test_fr_7_2_outstanding_and_owed_by_others_on_demand(client: TestClient, seed: Seed) -> None:
    b = bill(seed, 1, FAR)
    w = waiting(seed)
    errands = [seed.g.note(f"Call the plumber {n}.", act(f"Call the plumber {n}",
               action=f"call the plumber {n}")) for n in range(3)]  # fmt: skip
    seed.cycle()
    owed = client.get("/v1/actions", params={"kind": "waiting_on"}).json()
    assert [a["item"]["id"] for a in owed["actions"]] == [w]
    one = owed["actions"][0]
    assert (one["kind"], one["kind_words"], one["other_party"]) == (
        "waiting_on",
        "Waiting on",
        "Anna",
    )
    assert one["since"] == "2026-12-01"  # a local day, not a time (FR-18.13, FR-20.16)
    assert owed["next_before"] is None
    must = client.get("/v1/actions", params={"kind": "must_do"}).json()
    assert [a["item"]["id"] for a in must["actions"]] == [b]
    # 20 at a time by default; `before` pages on, newest first.
    first = client.get("/v1/actions", params={"kind": "errand", "limit": 2}).json()
    assert [a["item"]["id"] for a in first["actions"]] == [errands[2], errands[1]]
    assert first["next_before"] == first["actions"][-1]["id"]
    rest = client.get(
        "/v1/actions", params={"kind": "errand", "limit": 2, "before": first["next_before"]}
    ).json()
    assert [a["item"]["id"] for a in rest["actions"]] == [errands[0]]
    assert rest["next_before"] is None
    assert client.get("/v1/actions", params={"kind": "urgent"}).status_code == 422
    assert client.get("/v1/actions", params={"kind": "errand", "limit": 0}).status_code == 422


def test_fr_7_4_today_shows_only_dated_or_requested(client: TestClient, seed: Seed) -> None:
    soon = bill(seed, 1, NOTICE)
    far = bill(seed, 2, FAR)
    milk = errand(seed)
    seed.cycle()
    # The owner takes the errand on: open, with no date. It is not surfaced on Today.
    assert decide(client, action_of(seed, milk)["id"], "accept").status_code == 200
    today = client.get("/v1/today").json()
    assert [a["item"]["id"] for a in today["actions"]] == [soon]
    assert today["more"] is False
    # ...but it is there when asked for: the work-through, and by kind.
    through, after = [], None
    while True:
        r = client.get("/v1/actions/next", params={"after": after} if after else {})
        if r.status_code == 204:
            break
        through.append(r.json()["item"]["id"])
        after = r.json()["id"]
    assert through == [soon, far, milk]
    assert [a["item"]["id"] for a in client.get("/v1/actions?kind=errand").json()["actions"]] == [
        milk
    ]


def test_fr_7_8_work_through_gives_one_at_a_time(client: TestClient, seed: Seed) -> None:
    late = bill(seed, 1, date(2027, 1, 2))
    seed.cycle(date(2027, 1, 1))  # seen before its day: it entered on its own (review I3)
    due = bill(seed, 2, FAR)
    proposal = passport(seed)
    seed.cycle()
    first = client.get("/v1/actions/next")
    assert first.status_code == 200 and first.json()["item"]["id"] == late
    assert first.json()["late"] is True
    second = client.get("/v1/actions/next", params={"after": first.json()["id"]}).json()
    assert second["item"]["id"] == due and second["late"] is False
    third = client.get("/v1/actions/next", params={"after": second["id"]}).json()
    assert third["item"]["id"] == proposal and third["state"] == "proposed"
    last = client.get("/v1/actions/next", params={"after": third["id"]})
    assert (last.status_code, last.content) == (204, b"")


def test_fr_7_9_next_action_proposed_then_accepted_or_replaced(
    client: TestClient, seed: Seed, audit_rows: Callable[[], list[dict[str, Any]]]
) -> None:
    item = passport(seed)
    seed.cycle()
    a = action_of(seed, item)
    got = client.get(f"/v1/actions/{a['id']}").json()
    assert (got["state"], got["title"], got["title_proposed"], got["promoted"]) == (
        "proposed",
        "renew it",
        True,
        "not yet",
    )
    assert got["item"]["id"] == item and got["quote"] == "Renew the passport by 1.3.2027"
    assert (got["quote_source"], got["derived"]) == ("original", False)
    accepted = decide(client, a["id"], "accept")
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert (body["state"], body["title"], body["title_proposed"], body["promoted"]) == (
        "open",
        "renew it",
        False,
        "by you",
    )
    replaced = decide(
        client,
        a["id"],
        "replace",
        next_action="book a photo booth time",
        trigger="after work",
        trigger_on="2027-01-08",
    ).json()
    assert (replaced["title"], replaced["next_action"], replaced["trigger"]) == (
        "book a photo booth time",
        "book a photo booth time",
        "after work",
    )
    assert (replaced["trigger_on"], replaced["title_proposed"]) == ("2027-01-08", False)
    row = action_of(seed, item)
    assert (row["next_state"], row["next_action"], row["owner_trigger_on"]) == (
        "replaced",
        "book a photo booth time",
        "2027-01-08",
    )
    assert seed.g.changes(item) == ["action.propose", "action.accept", "action.replace"]
    decided = ("action.accept", "action.replace")
    lines = [r for r in audit_rows() if r["op"] in decided]
    assert [(r["op"], r["purpose"], r["item_id"]) for r in lines] == [
        ("action.accept", "owner", item),
        ("action.replace", "owner", item),
    ]
    assert all("photo" not in str(v) for r in audit_rows() for v in r.values())
    # An action the owner rejects closes with the reason.
    other = bill(seed, 3, FAR, action="maksa lasku 3")
    seed.cycle()
    r = decide(client, action_of(seed, other)["id"], "reject", reason="made-up: paid already")
    assert (r.json()["state"], action_of(seed, other)["outcome"]) == ("closed", "rejected")
    too_long = decide(client, a["id"], "replace", next_action="x" * 201)
    assert too_long.status_code == 422
    assert decide(client, a["id"], "shout").status_code == 422


def test_fr_7_6_deferred_returns_on_its_date_and_shows_it(client: TestClient, seed: Seed) -> None:
    item = bill(seed, 1, NOTICE)
    seed.cycle()
    a = action_of(seed, item)
    for until in ("2027-01-05", "2027-01-04", "not a day"):
        r = decide(client, a["id"], "defer", until=until)
        assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_decision")
    r = decide(client, a["id"], "defer", until="2027-01-10")
    assert r.status_code == 200 and r.json()["deferred_to"] == "2027-01-10"
    assert client.get("/v1/today").json()["actions"] == []
    seed.at(date(2027, 1, 10))
    back = client.get("/v1/today").json()
    assert [(x["id"], x["deferred_to"]) for x in back["actions"]] == [(a["id"], "2027-01-10")]
    cal = client.get("/v1/calendar", params={"from": "2027-01-01", "to": "2027-01-31"}).json()
    assert [d["date"] for d in cal["days"]] == ["2027-01-10"]  # FR-20.15: it shows on its day


def test_fr_18_6_drop_needs_a_reason_and_deletes_nothing(client: TestClient, seed: Seed) -> None:
    item = bill(seed, 1, NOTICE)
    seed.cycle()
    a = action_of(seed, item)
    r = decide(client, a["id"], "drop")
    assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_decision")
    r = decide(client, a["id"], "drop", reason="   ")
    assert r.status_code == 422
    r = decide(client, a["id"], "drop", reason="made-up: not mine to pay")
    assert r.status_code == 200 and r.json()["state"] == "closed"
    row = action_of(seed, item)
    assert (row["outcome"], row["reason"]) == ("dropped", "made-up: not mine to pay")
    assert client.get(f"/v1/items/{item}").status_code == 200
    assert client.get(f"/v1/actions/{a['id']}").json()["state"] == "closed"
    assert client.get("/v1/today").json()["actions"] == []


def test_fr_20_6_every_row_says_why(client: TestClient, seed: Seed) -> None:
    b = bill(seed, 1, NOTICE)
    passport(seed)
    waiting(seed)
    seed.cycle()
    seen = [
        *client.get("/v1/today").json()["actions"],
        *client.get("/v1/actions?kind=waiting_on").json()["actions"],
        *[
            x
            for d in client.get("/v1/calendar?from=2027-01-01&to=2027-01-31").json()["days"]
            for x in d["actions"]
        ],
    ]
    assert len(seen) >= 3
    for x in seen:
        assert x["why"].startswith("Rule '"), x["why"]
        assert x["kind_words"] in KIND_WORDS.values()
        for code in ("must_do", "waiting_on", "just_know", "good_for_me"):
            assert code not in x["why"]
    a = action_of(seed, b)
    got = client.get(f"/v1/actions/{a['id']}").json()
    assert got["why"] == "Rule 'a due date and a consequence' on the words: 'muistutusmaksu 5 €'"
    assert got["promoted"] == "by the date someone else set"
    chose = decide(client, a["id"], "kind", kind="errand").json()
    assert (chose["kind"], chose["kind_words"]) == ("errand", "Errand")
    assert chose["why"].startswith("You chose Errand. By rule it was Must do: Rule '")


def test_fr_20_8_today_never_holds_more_than_four(client: TestClient, seed: Seed) -> None:
    for n in range(9):
        bill(seed, n, NOTICE - timedelta(days=n % 3))
    seed.cycle()
    today = client.get("/v1/today").json()
    assert len(today["actions"]) == 4
    assert today["more"] is True
    days = [a["due_on"] for a in today["actions"]]
    assert days == sorted(days)


def test_fr_20_10_today_leads_with_one_line(client: TestClient, seed: Seed) -> None:
    bill(seed, 1, NOTICE)
    bill(seed, 2, date(2027, 1, 8))
    seed.cycle()
    assert client.get("/v1/today").json()["line"] == (
        "Next: maksa lasku 1 by Thursday 7 January 2027."
    )


def _schemas(spec: dict[str, Any], name: str, seen: set[str]) -> None:
    if name in seen:
        return
    seen.add(name)
    for ref in _refs(spec["components"]["schemas"][name]):
        _schemas(spec, ref, seen)


def _refs(node: Any) -> list[str]:
    if isinstance(node, dict):
        found = [node["$ref"].rsplit("/", 1)[1]] if "$ref" in node else []
        return found + [r for v in node.values() for r in _refs(v)]
    if isinstance(node, list):
        return [r for v in node for r in _refs(v)]
    return []


def _integer_fields(schema: dict[str, Any]) -> set[str]:
    return {
        name
        for name, field in schema.get("properties", {}).items()
        if '"integer"' in json.dumps(field)
    }


def test_fr_20_34_no_route_returns_a_count_of_open_actions(client: TestClient, seed: Seed) -> None:
    spec = create_app(Config()).openapi()
    names: set[str] = set()
    for out in (
        "TodayOut",
        "CalendarOut",
        "ActionOut",
        "ActionPage",
        "ItemActions",
        "ReminderSettings",
    ):
        _schemas(spec, out, names)
    fields = {
        f for n in names - {"ItemOut"} for f in _integer_fields(spec["components"]["schemas"][n])
    }
    # The only integer is the optimistic version the owner sends back (Review Focus 2).
    assert fields == {"version"}
    status = spec["components"]["schemas"]["Status"]["properties"]
    assert status["actions"]["type"] == "string" and status["reminders"]["type"] == "string"
    for n in range(6):
        bill(seed, n, NOTICE)
    seed.cycle()
    body = client.get("/v1/today").text
    for word in ("count", "total", "hidden", "remaining"):
        assert word not in body


def test_fr_20_36_empty_today_reads_as_success(client: TestClient, seed: Seed) -> None:
    bill(seed, 1, FAR)  # dated, but not within the notice days
    seed.cycle()
    assert client.get("/v1/today").json() == {
        "line": "Nothing is due in the next three days.",
        "actions": [],
        "more": False,
    }


def test_fr_20_37_return_after_absence_is_quiet(client: TestClient, seed: Seed) -> None:
    bill(seed, 1, NOTICE)
    seed.cycle()
    away = NOTICE + timedelta(days=30)
    seed.at(away)
    today = client.get("/v1/today").json()
    assert today["line"] == "Next: maksa lasku 1 by Thursday 7 January 2027."
    assert today["actions"][0]["late"] is True
    text = client.get("/v1/today").text.casefold()
    for word in ("missed", "streak", "overdue", "days ago", "away", "welcome back", "forget"):
        assert word not in text
    status = client.get("/v1/status").json()
    assert "missed" not in str(status).casefold()


def test_review_focus_2_stale_decision_is_refused_not_merged(
    client: TestClient, seed: Seed
) -> None:
    item = passport(seed)
    seed.cycle()
    a = action_of(seed, item)
    old = client.get(f"/v1/actions/{a['id']}").json()["version"]
    ok = client.post(f"/v1/actions/{a['id']}/decision", json={"op": "accept", "version": old})
    assert ok.status_code == 200
    stale = client.post(
        f"/v1/actions/{a['id']}/decision",
        json={"op": "drop", "reason": "made-up", "version": old},
    )
    assert (stale.status_code, stale.json()["error"]["code"]) == (409, "stale_decision")
    assert action_of(seed, item)["state"] == "open"
    missing = client.post("/v1/actions/no-such-id/decision", json={"op": "done", "version": 0})
    assert missing.status_code == 404
    assert client.get("/v1/actions/no-such-id").status_code == 404


def test_reminder_settings_validate_and_persist(
    client: TestClient, seed: Seed, audit_rows: Callable[[], list[dict[str, Any]]]
) -> None:
    assert client.get("/v1/settings/reminder").json() == {"on": False, "time": "08:00"}
    assert client.get("/v1/status").json()["reminders"] == "off"
    for bad in ("25:00", "7:30", "08:60", "", "08:00:00"):
        r = client.put("/v1/settings/reminder", json={"on": True, "time": bad})
        assert r.status_code == 422, bad
    assert client.get("/v1/settings/reminder").json() == {"on": False, "time": "08:00"}
    r = client.put("/v1/settings/reminder", json={"on": True, "time": "07:30"})
    assert r.status_code == 200 and r.json() == {"on": True, "time": "07:30"}
    assert client.get("/v1/settings/reminder").json() == {"on": True, "time": "07:30"}
    assert "settings.change" in [row["op"] for row in audit_rows()]
    # The status says why a reminder would not arrive, in words.
    assert client.get("/v1/status").json()["reminders"] == "no push key"
    with write_tx(seed.g.ops):
        seed.g.ops.execute(
            "INSERT INTO setting (key, value) VALUES ('push.public_key', '\"made-up-key\"')"
        )
    assert client.get("/v1/status").json()["reminders"] == "no phone has turned them on"


def test_status_says_whether_actions_are_up_to_date(client: TestClient, seed: Seed) -> None:
    bill(seed, 1, NOTICE)
    assert client.get("/v1/status").json()["actions"] == "catching up"
    seed.cycle()
    assert client.get("/v1/status").json()["actions"] == "up to date"


def test_con_3_8_action_routes_need_a_session(anon: TestClient) -> None:
    for method, path in (
        ("GET", "/v1/today"),
        ("GET", "/v1/actions/next"),
        ("GET", "/v1/actions?kind=errand"),
        ("GET", "/v1/actions/x"),
        ("GET", "/v1/items/x/actions"),
        ("POST", "/v1/actions/x/decision"),
        ("GET", "/v1/calendar"),
        ("GET", "/v1/settings/reminder"),
        ("PUT", "/v1/settings/reminder"),
    ):
        r = anon.request(method, path)
        assert (r.status_code, r.json()["error"]["code"]) == (401, "not_signed_in"), path


def test_action_reads_hide_a_risk_flagged_item(client: TestClient, seed: Seed) -> None:
    item = bill(seed, 1, NOTICE)
    seed.cycle()
    a = action_of(seed, item)
    with write_tx(seed.g.conn):
        seed.g.conn.execute(
            "INSERT INTO item_flag (item_id, kind, source, at) "
            "VALUES (?, 'risk', 'word_list', '2027-01-05T09:00:00Z')",
            (item,),
        )
    assert client.get("/v1/today").json()["actions"] == []
    assert client.get(f"/v1/actions/{a['id']}").status_code == 404
    assert client.get("/v1/actions/next").status_code == 204


def test_decisions_are_refused_across_sites(client: TestClient, seed: Seed) -> None:
    item = bill(seed, 1, NOTICE)
    seed.cycle()
    a = action_of(seed, item)
    r = client.post(
        f"/v1/actions/{a['id']}/decision",
        json={"op": "done", "version": a["version"]},
        headers={"Origin": "https://evil.example"},
    )
    assert (r.status_code, r.json()["error"]["code"]) == (403, "cross_site_request")
    assert action_of(seed, item)["state"] == "open"


def test_fr_18_11_an_items_actions_show_on_it_with_state_and_why(
    client: TestClient, seed: Seed, audit_rows: Callable[[], list[dict[str, Any]]]
) -> None:
    item = bill(seed, 1, NOTICE)
    other = errand(seed)
    seed.cycle()
    a = action_of(seed, item)
    r = client.get(f"/v1/items/{item}/actions")
    assert r.status_code == 200
    assert [(x["id"], x["state"]) for x in r.json()["actions"]] == [(a["id"], "open")]
    assert r.json()["actions"][0]["why"]
    assert decide(client, a["id"], "drop", reason="made-up: paid already").status_code == 200
    # A closed action stays visible on its item, with its reason (FR-18.6, FR-18.11).
    closed = client.get(f"/v1/items/{item}/actions").json()["actions"]
    assert [(x["state"], x["reason"]) for x in closed] == [("closed", "made-up: paid already")]
    others = client.get(f"/v1/items/{other}/actions").json()["actions"]
    assert [x["item"]["id"] for x in others] == [other]
    assert client.get("/v1/items/0190a0b0-0000-7000-8000-00000000ffff/actions").status_code == 404
    reads = [row for row in audit_rows() if row["op"] == "action.read" and row["item_id"] == item]
    assert reads
    with write_tx(seed.g.conn):
        seed.g.conn.execute(
            "INSERT INTO item_flag (item_id, kind, source, at) "
            "VALUES (?, 'risk', 'word_list', '2027-01-05T09:00:00Z')",
            (other,),
        )
    assert client.get(f"/v1/items/{other}/actions").json()["actions"] == []
