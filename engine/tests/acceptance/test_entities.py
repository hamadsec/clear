"""People and places found by Clear, by the api (Phase 4 Task 5): FR-4.1, FR-4.4, FR-13.3.
index.db read-only; every name and row re-checked against base. Every text here is made up
(FR-21.10)."""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from fastapi.testclient import TestClient

from clear.db import open_db
from clear.stores import Store, db_path
from tests.acceptance.ask_bench import WorkerStub


def add_fact(stub: WorkerStub, item_id: str, kind: str, value: str) -> str:
    """A made-up applied proposal with one fact, as the worker would write it."""
    pid, fid = str(uuid.uuid7()), str(uuid.uuid7())
    conn = open_db(db_path(stub.cfg, Store.HOLDINGS))
    try:
        conn.execute(
            "INSERT INTO proposal (id, item_id, vocabulary, model, created_at, status, body) "
            "VALUES (?, ?, 'derive/1', 'made/up', '2027-01-01T00:00:00.000000Z', 'applied', '{}')",
            (pid, item_id),
        )
        conn.execute(
            "INSERT INTO fact (id, item_id, proposal_id, type, value, span_start, span_end, "
            "confidence, model, derived_at) VALUES (?, ?, ?, ?, ?, 0, 1, 0.9, 'made/up', "
            "'2027-01-01T00:00:00.000000Z')",
            (fid, item_id, pid, kind, value),
        )
    finally:
        conn.close()
    return fid


def entities(c: TestClient, **params: Any) -> list[dict[str, Any]]:
    r = c.get("/v1/entities", params=params)
    assert r.status_code == 200, r.text
    found: list[dict[str, Any]] = r.json()["entities"]
    return found


def on(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(tzinfo=UTC)


def test_fr_4_1_people_and_places_are_listed_and_linked_from_facts(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    a = worker_stub.note("Made-up: Kerttu Vaara visited Rauma.")
    fa = add_fact(worker_stub, a, "person", "Kerttu Vaara")
    add_fact(worker_stub, a, "place", "Rauma")
    add_fact(worker_stub, a, "date", "huomenna")
    b = worker_stub.note("Made-up: a letter from Kerttu Vaara.")
    add_fact(worker_stub, b, "person", "KERTTU VAARA")
    worker_stub.index()
    found = entities(client)
    assert [(e["kind"], e["name"], e["items"], e["derived"]) for e in found] == [
        ("person", "Kerttu Vaara", 2, True),
        ("place", "Rauma", 1, True),
    ]
    assert [e["name"] for e in entities(client, kind="place")] == ["Rauma"]
    assert [e["name"] for e in entities(client, q="kerttu")] == ["Kerttu Vaara"]
    assert entities(client, q="nobody of that name") == []
    # The item page's facts link to their person or place; other facts link nowhere.
    r = client.get(f"/v1/items/{a}/interpretation")
    facts = {f["id"]: f for f in r.json()["facts"]}
    person = next(e for e in found if e["kind"] == "person")
    assert facts[fa]["entity_id"] == person["id"]
    assert sorted(f["entity_id"] is None for f in facts.values()) == [False, False, True]


def test_fr_4_4_a_person_page_lists_items_in_order_with_dates(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    late = worker_stub.note("Made-up: Jorma Salmi again.", captured=on("2026-11-02T10:00:00"))
    early = worker_stub.note("Made-up: met Jorma Salmi.", captured=on("2024-06-15T08:00:00"))
    for item in (late, early):
        add_fact(worker_stub, item, "person", "Jorma Salmi")
    worker_stub.index()
    (jorma,) = entities(client)
    r = client.get(f"/v1/entities/{jorma['id']}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["entity"] == jorma
    assert [m["item"]["id"] for m in body["history"]] == [early, late]
    assert [m["happened_at"][:10] for m in body["history"]] == ["2024-06-15", "2026-11-02"]
    assert all(m["item"]["title"] for m in body["history"])


def test_review_focus_1_a_retracted_item_leaves_its_people_at_once(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    gone = worker_stub.note("Made-up: Urho Niemi.")
    add_fact(worker_stub, gone, "person", "Urho Niemi")
    worker_stub.index()
    (urho,) = entities(client)
    worker_stub.retract(gone)  # the index still holds it; base does not
    assert entities(client) == []
    assert client.get(f"/v1/entities/{urho['id']}").status_code == 404


def test_risk_flagged_items_are_never_grouped(client: TestClient, worker_stub: WorkerStub) -> None:
    risky = worker_stub.note("Made-up: a worrying note about Raili Harju.", risk=True)
    add_fact(worker_stub, risky, "person", "Raili Harju")
    worker_stub.index()
    assert entities(client) == []
    r = client.get(f"/v1/items/{risky}/interpretation")
    assert all(f["entity_id"] is None for f in r.json()["facts"])


def test_fr_6_3_while_search_catches_up_an_empty_list_says_so(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    # Before the worker made the index, and while an item waits to be indexed, the list says
    # it is catching up rather than that Clear found nobody.
    r = client.get("/v1/entities")
    assert r.json() == {"entities": [], "state": "catching_up"}
    assert client.get("/v1/entities/1").status_code == 404
    worker_stub.index()
    assert client.get("/v1/entities").json()["state"] == "ok"
    item = worker_stub.note("Made-up: Elsa Harju.")
    add_fact(worker_stub, item, "person", "Elsa Harju")
    assert client.get("/v1/entities").json() == {"entities": [], "state": "catching_up"}
    worker_stub.index()
    body = client.get("/v1/entities").json()
    assert body["state"] == "ok" and [e["name"] for e in body["entities"]] == ["Elsa Harju"]


def test_odd_requests_are_refused_plainly(client: TestClient, worker_stub: WorkerStub) -> None:
    item = worker_stub.note("Made-up: Kalle Mäntylä.")
    add_fact(worker_stub, item, "person", "Kalle Mäntylä")
    worker_stub.index()
    assert [e["name"] for e in entities(client)] == ["Kalle Mäntylä"]
    assert client.get("/v1/entities", params={"kind": "thing"}).status_code == 422
    assert client.get("/v1/entities", params={"q": "x" * 201}).status_code == 422
    assert client.get("/v1/entities", params={"limit": 0}).status_code == 422
    for bad in ("0", "-1", "abc", str(2**63)):
        assert client.get(f"/v1/entities/{bad}").status_code == 422, bad
    assert client.get("/v1/entities/999999").status_code == 404
    for q in ('"', "*", "' OR 1=1 --", "کیا", "\U0001f600"):
        assert entities(client, q=q) == []


def test_entities_are_read_by_the_owner_only_and_the_words_never_recorded(
    client: TestClient,
    worker_stub: WorkerStub,
    audit_rows: Callable[[], list[dict[str, Any]]],
) -> None:
    item = worker_stub.note("Made-up: Tyyne Kuusi.")
    add_fact(worker_stub, item, "person", "Tyyne Kuusi")
    worker_stub.index()
    entities(client, q="tyyne")
    rows = [r for r in audit_rows() if r["op"] == "entities.read"]
    assert rows and all(r["item_id"] is None for r in rows)
    assert "tyyne" not in " ".join(str(v) for r in audit_rows() for v in r.values()).casefold()
    client.cookies.clear()
    assert client.get("/v1/entities").status_code == 401
    assert client.get("/v1/entities/1").status_code == 401


def test_fr_6_3_before_the_first_grouping_after_the_upgrade_the_list_is_catching_up(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    """Review M1: every item is indexed (words are up to date) but the worker has not yet
    grouped people and places: the entity tables are missing, or the grouping mark is. The
    list says it is catching up, never an empty "nobody"."""
    item = worker_stub.note("Made-up: Aarne Vuori.")
    add_fact(worker_stub, item, "person", "Aarne Vuori")
    worker_stub.index()
    index = open_db(db_path(worker_stub.cfg, Store.INDEX))
    try:
        index.execute("DELETE FROM entity_item")
        index.execute("DELETE FROM entity")
        index.execute("DELETE FROM index_mark WHERE name = 'entities'")
    finally:
        index.close()
    assert client.get("/v1/entities").json() == {"entities": [], "state": "catching_up"}
    worker_stub.index()  # the next cycle groups every item from base
    body = client.get("/v1/entities").json()
    assert body["state"] == "ok" and [e["name"] for e in body["entities"]] == ["Aarne Vuori"]
    index = open_db(db_path(worker_stub.cfg, Store.INDEX))
    try:
        index.execute("DROP TABLE entity_item")  # an index not yet migrated to the tables
    finally:
        index.close()
    assert client.get("/v1/entities").json() == {"entities": [], "state": "catching_up"}
