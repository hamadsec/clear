"""The monthly cap: spend in the install's calendar month, the estimate, and the bound."""

import random
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from clear.interpret.openrouter import ModelError
from clear.interpret.spend import estimate_usd, month_spent
from tests.unit.interpret_helpers import (
    CHAT_MODEL,
    MESSAGES,
    Env,
    Recorder,
    chat_reply,
    make_env,
)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return make_env(tmp_path)


def _derive(client: object, estimate: float) -> object:
    return client.call(  # type: ignore[attr-defined]
        "derive",
        item_id=None,
        digest=None,
        messages=MESSAGES,
        schema=None,
        estimate_usd=estimate,
        max_tokens=100,
    )


def test_nfr_9_1_spend_never_exceeds_cap_by_more_than_one_estimate(env: Env) -> None:
    rng = random.Random(20261221)  # noqa: S311 - test data, not security
    cap = 1.0
    estimates: list[float] = []
    current = {"estimate": 0.0}

    def handler(request: httpx.Request) -> httpx.Response:
        # Reported costs up to twice the estimate (pre-flight F23).
        return chat_reply(cost=rng.uniform(0, 2 * current["estimate"]))

    client = env.client(Recorder(handler), env.settings(cap_usd=cap))
    blocked = 0
    for _ in range(200):
        current["estimate"] = rng.uniform(0.005, 0.05)
        estimates.append(current["estimate"])
        try:
            _derive(client, current["estimate"])
        except ModelError as e:
            assert e.kind == "cap_reached"
            blocked += 1
    spent = month_spent(env.ops, tz="UTC", now=datetime.now(UTC))
    assert blocked > 0
    assert spent <= cap + max(estimates)


def test_a_reported_cost_above_its_estimate_is_kept_and_blocks_the_next_call(env: Env) -> None:
    env.seed_spend(9.90)
    rec = Recorder(lambda r: chat_reply(cost=0.09))
    client = env.client(rec, env.settings(cap_usd=10.0))
    _derive(client, 0.05)  # 9.90 + 0.05 <= 10, so it is sent; it reports 0.09
    row = env.calls()[-1]
    assert row["cost_basis"] == "reported" and row["cost_usd"] == pytest.approx(0.09)
    with pytest.raises(ModelError) as e:
        _derive(client, 0.05)  # 9.99 + 0.05 > 10
    assert e.value.kind == "cap_reached" and len(rec.requests) == 1


def test_unreported_cost_counts_at_its_estimate(env: Env) -> None:
    rec = Recorder(lambda r: chat_reply(cost=None))
    reply = _derive(env.client(rec), 0.04)
    assert reply.cost_usd == pytest.approx(0.04)  # type: ignore[attr-defined]
    (row,) = env.calls()
    assert row["cost_basis"] == "estimated" and row["cost_usd"] == pytest.approx(0.04)
    assert month_spent(env.ops, tz="UTC", now=datetime.now(UTC)) == pytest.approx(0.04)


def test_an_in_flight_call_holds_its_estimate_against_the_cap(env: Env) -> None:
    """A second client on its own connection, starting while the first waits on the provider,
    sees the first call's estimate as spent: concurrent calls cannot pass the cap together."""
    env.seed_spend(9.95)
    other = env.client(Recorder(lambda r: chat_reply(cost=0.01)), ops=env.second_ops())
    inner: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        try:
            _derive(other, 0.03)
            inner.append("sent")
        except ModelError as e:
            inner.append(e.kind)
        return chat_reply(cost=0.01)

    _derive(env.client(Recorder(handler)), 0.03)
    assert inner == ["cap_reached"]
    assert month_spent(env.ops, tz="UTC", now=datetime.now(UTC)) == pytest.approx(9.96)


def test_month_turns_in_the_install_timezone(env: Env) -> None:
    # 2027-01-01 01:30 in Helsinki (UTC+2) is still 31 December in UTC.
    now = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
    env.seed_spend(1.00, datetime(2026, 12, 31, 21, 59, tzinfo=UTC))  # 23:59 Helsinki, December
    env.seed_spend(0.25, datetime(2026, 12, 31, 22, 0, tzinfo=UTC))  # 00:00 Helsinki, January
    env.seed_spend(0.50, datetime(2026, 12, 31, 23, 0, tzinfo=UTC))
    assert month_spent(env.ops, tz="Europe/Helsinki", now=now) == pytest.approx(0.75)
    assert month_spent(env.ops, tz="UTC", now=now) == pytest.approx(1.75)


def test_reading_resumes_when_the_month_turns_or_the_cap_is_raised(env: Env) -> None:
    env.seed_spend(10.0, datetime(2026, 11, 30, 12, 0, tzinfo=UTC))
    assert month_spent(env.ops, tz="UTC", now=datetime(2026, 12, 1, 0, 0, tzinfo=UTC)) == 0
    env.seed_spend(10.0)
    rec = Recorder(lambda r: chat_reply())
    with pytest.raises(ModelError):
        _derive(env.client(rec, env.settings(cap_usd=10.0)), 0.01)
    _derive(env.client(rec, env.settings(cap_usd=11.0)), 0.01)
    assert len(rec.requests) == 1


def test_estimate_is_deliberately_high(env: Env) -> None:
    row = env.ops.execute("SELECT * FROM model_catalog WHERE model = ?", (CHAT_MODEL,)).fetchone()
    got = estimate_usd(row, input_chars=3000, images=2, audio_bytes=50_000, max_tokens=1000)
    expected = (3000 / 3 + 2 * 1500 + 50_000 / 500) * 0.000001 + 1000 * 0.000004
    assert got == pytest.approx(expected)


def test_a_model_with_no_price_cannot_be_estimated(env: Env) -> None:
    env.ops.execute("UPDATE model_catalog SET prompt_usd = NULL")
    row = env.ops.execute("SELECT * FROM model_catalog WHERE model = ?", (CHAT_MODEL,)).fetchone()
    with pytest.raises(ValueError, match="price"):
        estimate_usd(row, input_chars=1, images=0, audio_bytes=0, max_tokens=1)
