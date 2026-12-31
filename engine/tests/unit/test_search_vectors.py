"""Meaning entries: which passages are embedded, when, at what cost (Phase 4 Task 2).

Every text here is made up (FR-21.10). No test reaches the real OpenRouter.
"""

import math
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from clear.search import estimate, indexer, vectors
from clear.search.passages import ASK_EXCERPTS, PASSAGE_MAX
from tests.unit.interpret_helpers import COMPLETION_USD, PROMPT_USD
from tests.unit.search_helpers import EARLY, NOW, Embedder, Idx, hashed_vector, make_idx, stamp


@pytest.fixture
def idx(tmp_path: Path) -> Iterator[Idx]:
    i = make_idx(tmp_path)
    yield i
    for c in (i.index, i.holdings, i.env.ops, i.env.audit_conn):
        c.close()


def _vector_states(idx: Idx, item_id: str) -> set[str]:
    return {r[0] for r in idx.rows("SELECT vector FROM passage WHERE item_id = ?", item_id)}


def test_nearest_finds_the_passage_that_shares_words(idx: Idx) -> None:
    a = idx.note("Made-up: the lighthouse keeper paints the boat.")
    b = idx.note("Made-up: a recipe for rye bread and butter.")
    idx.drain(embed=True, s=idx.settings(embed_from=EARLY))
    near = vectors.nearest(
        idx.index, hashed_vector("lighthouse boat"), layers=("own",), live_only=False, k=2
    )
    first = idx.rows("SELECT item_id FROM passage WHERE id = ?", near[0][0])[0][0]
    assert first == a and len(near) == 2
    assert (
        vectors.nearest(
            idx.index, hashed_vector("bread"), layers=("external",), live_only=False, k=2
        )
        == []
    )
    assert b in {r[0] for r in idx.rows("SELECT item_id FROM passage WHERE vector = 'done'")}


def test_risk_flagged_passages_are_never_embedded(idx: Idx) -> None:
    risky = idx.note("Made-up words that matched the list: hiddenmarker.", risk=True)
    plain = idx.note("Made-up plain note: sunflower.")
    idx.drain(embed=True, s=idx.settings(embed_from=EARLY))
    assert _vector_states(idx, risky) == {"skipped"}
    assert _vector_states(idx, plain) == {"done"}
    assert not any("hiddenmarker" in t for t in idx.embedder.sent)
    assert any("sunflower" in t for t in idx.embedder.sent)
    # Word search still finds it: it is the owner's record.
    from clear.search.words import search_index

    hits = search_index(idx.index, "hiddenmarker", layers=("own",), live_only=False, limit=5)
    assert [h.item_id for h in hits] == [risky]


def test_held_vectors_wait_for_the_owner(idx: Idx) -> None:
    moment = stamp(NOW - timedelta(hours=1))
    before = idx.note("Made-up older note: blueberry.", recorded=NOW - timedelta(days=3))
    after = idx.note("Made-up newer note: cloudberry.", recorded=NOW)
    s = idx.settings(embed_from=moment)
    idx.drain(embed=True, s=s)
    assert _vector_states(idx, before) == {"held"}
    assert _vector_states(idx, after) == {"done"}
    assert not any("blueberry" in t for t in idx.embedder.sent)
    assert indexer.index_status(idx.index, idx.holdings).state == "meaning_held"
    assert indexer.queue_held_vectors(idx.index) == 1
    idx.drain(embed=True, s=s)
    assert _vector_states(idx, before) == {"done"}
    assert any("blueberry" in t for t in idx.embedder.sent)
    assert indexer.index_status(idx.index, idx.holdings).state == "up_to_date"
    # Once the owner said yes, a later re-reading of an old item is embedded too.
    doc = idx.document()
    idx.holdings.execute(
        "UPDATE item SET recorded_at = ? WHERE id = ?", (stamp(NOW - timedelta(days=9)), doc)
    )
    idx.reading(doc, "Made-up reading: lingonberry.")
    idx.drain(embed=True, s=s)
    assert _vector_states(idx, doc) == {"done"}


def test_nfr_9_1_cap_pauses_vectors_not_words(idx: Idx) -> None:
    item = idx.note("Made-up note: raspberry.")
    s = idx.settings(embed_from=EARLY, cap_usd=0.0)
    report = idx.cycle(embed=True, s=s)
    assert report.items == 1 and report.passages == 1 and report.vectors == 0
    assert report.paused is not None and "monthly limit" in report.paused
    assert idx.rec is not None and idx.rec.requests == []
    from clear.search.words import search_index

    assert [
        h.item_id
        for h in search_index(idx.index, "raspberry", layers=("own",), live_only=False, limit=5)
    ] == [item]
    st = indexer.index_status(idx.index, idx.holdings)
    assert st.state == "words_only" and st.reason is not None and "monthly limit" in st.reason
    # Room again: the vectors are made.
    idx.drain(embed=True, s=idx.settings(embed_from=EARLY))
    assert _vector_states(idx, item) == {"done"}
    assert indexer.index_status(idx.index, idx.holdings).state == "up_to_date"


def test_wrong_vector_size_is_refused_not_truncated(idx: Idx) -> None:
    item = idx.note("Made-up note: gooseberry.")
    idx.embedder = Embedder(size=1024)
    report = idx.cycle(embed=True, s=idx.settings(embed_from=EARLY))
    assert report.vectors == 0
    assert report.paused is not None and "wrong size" in report.paused
    assert _vector_states(idx, item) == {"wanted"}
    assert idx.rows("SELECT count(*) FROM passage_vec")[0][0] == 0
    calls = idx.env.calls()
    assert [c["point"] for c in calls] == ["embed"]
    assert calls[0]["error_class"] == "bad_request" and calls[0]["outcome"] == "failed"
    st = indexer.index_status(idx.index, idx.holdings)
    assert st.state == "words_only" and st.reason is not None and "wrong size" in st.reason
    # Not tried again every cycle: the reply cost money and would be the same.
    idx.cycle(embed=True, s=idx.settings(embed_from=EARLY))
    assert len(idx.env.calls()) == 1


def test_embed_audit_line_names_the_item_only_for_one_items_batch(idx: Idx) -> None:
    one = idx.note("Made-up note: elderberry.")
    idx.drain(embed=True, s=idx.settings(embed_from=EARLY))
    idx.note("Made-up note two: mulberry.")
    idx.note("Made-up note three: cranberry.")
    idx.drain(embed=True, s=idx.settings(embed_from=EARLY))
    lines = idx.env.audit_conn.execute(
        "SELECT item_id FROM audit WHERE purpose = 'interpret:embed' ORDER BY seq"
    ).fetchall()
    assert [r[0] for r in lines] == [one, None]


def test_no_model_call_inside_an_index_transaction(idx: Idx) -> None:
    seen: list[bool] = []
    real = idx.embedder

    class Watch(Embedder):
        def __call__(self, request):  # type: ignore[no-untyped-def]
            seen.append(idx.index.in_transaction or idx.holdings.in_transaction)
            return real(request)

    idx.embedder = Watch()
    idx.note("Made-up note: blackcurrant.")
    idx.drain(embed=True, s=idx.settings(embed_from=EARLY))
    assert seen == [False]


def test_vector_estimate_sends_nothing_and_prices_from_catalog(idx: Idx) -> None:
    texts = ["Made-up held note one: apple tree.", "Made-up held note two: " + "pear " * 300]
    for t in texts:
        idx.note(t)
    idx.drain(embed=True)  # embed_from is late: everything waits
    assert idx.rec is not None and idx.rec.requests == []
    held = idx.rows("SELECT end - start FROM passage WHERE vector = 'held'")
    chars = sum(r[0] for r in held)
    assert chars == sum(map(len, texts)) and len(held) == 3  # the long note is two passages
    e = estimate.estimate_vectors(idx.index, idx.holdings, idx.ops, held=True)
    assert e.passages == 3 and e.chars == chars and not e.unpriced
    assert e.usd_high == pytest.approx(math.ceil(chars / 3) * PROMPT_USD)
    assert e.usd_low == pytest.approx(e.usd_high / 3)
    low, high = estimate.estimate_question(idx.ops)
    assert high > PROMPT_USD * ASK_EXCERPTS * PASSAGE_MAX / 3 + 1_000 * COMPLETION_USD
    assert low == pytest.approx(high / 3)
    assert idx.env.calls() == []
    idx.ops.execute("DELETE FROM model_catalog")
    assert estimate.estimate_vectors(idx.index, idx.holdings, idx.ops, held=True).unpriced


def test_a_layer_not_sent_to_models_waits_and_says_why(idx: Idx) -> None:
    ext = idx.note("Made-up external note: cloudberry jam.", layer="external")
    s = idx.settings(embed_from=EARLY, layers=frozenset({"own"}))
    idx.drain(embed=True, s=s)
    assert _vector_states(idx, ext) == {"wanted"}
    assert not any("cloudberry" in t for t in idx.embedder.sent)
    st = indexer.index_status(idx.index, idx.holdings)
    assert st.state == "words_only" and st.reason == indexer.LAYER_OFF
