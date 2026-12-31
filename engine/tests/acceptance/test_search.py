"""Word search by the api (Phase 4 Task 3): index.db read-only, locked.db's own words, every hit
re-checked against base. NFR-1.3, FR-11.4, FR-13.3, FR-20.13; Review Focus 1 and 2. Every text
here is made up (FR-21.10)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from clear.db import open_db
from clear.stores import Store, db_path
from tests.acceptance.ask_bench import WorkerStub


def search(c: TestClient, q: str, **params: Any) -> dict[str, Any]:
    r = c.get("/v1/search", params={"q": q, **params})
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def ids(found: dict[str, Any], group: str = "matches") -> list[str]:
    return list(dict.fromkeys(m["item"]["id"] for m in found[group]))


def test_words_find_items_with_excerpts_cut_from_base(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    note = worker_stub.note("Made-up: talossa asuu harmaa kissa, ja puutarhassa kasvaa omena.")
    worker_stub.index()
    found = search(client, "talo")
    assert ids(found) == [note] and found["state"] == "ok" and found["hidden"] == 0
    (m,) = found["matches"]
    assert m["source"] == "original" and m["derived"] is False
    assert "talossa" in m["excerpt"]
    for start, end in m["highlights"]:
        assert m["excerpt"][start:end].casefold().startswith("talo")


def test_a_fact_hit_is_named_as_derived(client: TestClient, worker_stub: WorkerStub) -> None:
    doc = worker_stub.document("Made-up receipt: sateenvarjo maksoi paljon.")
    conn = open_db(db_path(worker_stub.cfg, Store.HOLDINGS))
    try:
        conn.execute(
            "INSERT INTO proposal (id, item_id, vocabulary, model, created_at, status, body) "
            "VALUES ('p-made-up', ?, 'derive/1', 'made/up', '2027-01-01T00:00:00.000000Z', "
            "'applied', '{}')",
            (doc,),
        )
        conn.execute(
            "INSERT INTO fact (id, item_id, proposal_id, type, value, span_start, span_end, "
            "confidence, model, derived_at) VALUES ('f-made-up', ?, 'p-made-up', 'place', "
            "'Kuopio', 0, 1, 0.9, 'made/up', '2027-01-01T00:00:00.000000Z')",
            (doc,),
        )
    finally:
        conn.close()
    worker_stub.index()
    found = search(client, "kuopio")
    (m,) = found["matches"]
    assert (m["item"]["id"], m["source"], m["derived"], m["excerpt"]) == (
        doc,
        "fact",
        True,
        "Kuopio",
    )


def test_nfr_1_3_word_search_works_with_the_worker_down(client: TestClient) -> None:
    r = client.post("/v1/captures", data={"text": "Made-up: kanelipulla uunissa."})
    assert r.status_code == 201
    found = search(client, "kanelipulla")
    # The worker never indexed it here: the api says so instead of "nothing".
    assert found["state"] == "catching_up" and found["matches"] == []


def test_fr_11_4_locked_items_are_found_by_words_in_their_own_group(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    r = client.post(
        "/v1/captures", data={"text": "Made-up locked: lumiukko pihalla.", "locked": "true"}
    )
    locked = r.json()["id"]
    open_note = worker_stub.note("Made-up: lumiukko sulaa keväällä.")
    worker_stub.index()
    found = search(client, "lumiukko")
    assert ids(found) == [open_note]
    assert ids(found, "locked_matches") == [locked]
    (m,) = found["locked_matches"]
    assert m["item"]["layer"] == "locked" and "lumiukko" in m["excerpt"]


def test_review_focus_1_a_retracted_item_never_appears(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    item = worker_stub.note("Made-up: the ladder is behind the garage.")
    worker_stub.index()
    assert ids(search(client, "ladder")) == [item]
    worker_stub.retract(item)  # the index still holds it; base does not
    assert search(client, "ladder")["matches"] == []


def test_review_focus_1_a_reread_item_is_shown_from_its_current_reading(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    doc = worker_stub.document("Made-up old reading: vesimittari numero väärin.")
    worker_stub.index()
    worker_stub.reread(doc, "Made-up new reading: vesimittari numero oikein.")
    assert search(client, "vesimittari")["matches"] == []  # stale: never shown
    worker_stub.index()
    (m,) = search(client, "vesimittari")["matches"]
    assert "oikein" in m["excerpt"] and m["derived"] is True and m["reading_kind"] == "pdf-text"


ODD = [
    '"',
    "*",
    "NEAR(a b)",
    "a",
    "!!!",
    "\U0001f600\U0001f680",
    "کیا کل بارش ہوگی؟",
    "talo AND NOT -kissa^ col:x OR",
    "Kaffee ☕ کافی café",
    "x" * 10_000,
]


@pytest.mark.parametrize("q", ODD, ids=[f"odd-{i}" for i in range(len(ODD))])
def test_review_focus_2_odd_queries(client: TestClient, worker_stub: WorkerStub, q: str) -> None:
    worker_stub.note("Made-up: یہ ایک بنائی ہوئی بات ہے۔ کیا کل بارش ہوگی؟ talo ja kissa.")
    worker_stub.index()
    r = client.get("/v1/search", params={"q": q})
    assert r.status_code in (200, 422), r.text
    if r.status_code == 422:
        assert r.json()["error"]["code"] == "no_words"
        assert r.json()["error"]["message"] == "Type at least one word to search for."
    assert client.get("/v1/search", params={"q": "x" * 10_001}).status_code == 422


def test_urdu_question_words_find_the_urdu_note(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    note = worker_stub.note("یہ ایک بنائی ہوئی بات ہے۔ کیا کل بارش ہوگی؟")
    worker_stub.index()
    assert ids(search(client, "بارش")) == [note]


def test_fr_20_13_a_filter_says_how_many_it_hides(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    worker_stub.note("Made-up: mustikka metsässä.", captured=datetime.now(UTC) - timedelta(days=90))
    recent = worker_stub.note("Made-up: mustikka pihalla.")
    worker_stub.document("Made-up reading: mustikka kuitissa.")
    worker_stub.index()
    since = (datetime.now(UTC) - timedelta(days=30)).date().isoformat()
    found = search(client, "mustikka", **{"from": since, "kind": "note"})
    assert ids(found) == [recent]
    assert found["hidden"] == 2


def test_search_needs_a_session(anon: TestClient) -> None:
    assert anon.get("/v1/search", params={"q": "x"}).status_code == 401


def test_fr_20_13_hidden_counts_items_not_passages(
    client: TestClient, worker_stub: WorkerStub
) -> None:
    """Phase 4 review M1: a long note with the word in several passages is one hidden item."""
    sentence = "Made-up: lakka kasvaa suolla, ja suolla on hiljaista koko pitkän kesän ajan. "
    worker_stub.note(sentence * 60)
    worker_stub.index()
    conn = open_db(db_path(worker_stub.cfg, Store.INDEX))
    try:
        assert conn.execute("SELECT count(*) FROM passage").fetchone()[0] >= 3, "not vacuous"
    finally:
        conn.close()
    found = search(client, "lakka", kind="photo")
    assert found["matches"] == [] and found["hidden"] == 1
