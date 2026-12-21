"""Checking proposals by code and applying them in one write transaction (Task 6).

Every text here is made up (FR-21.10).
"""

import io
import json
import re
import sqlite3
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.db import open_db, write_tx
from clear.interpret.apply import (
    Rejected,
    apply_proposal,
    check,
    locate,
    record_bad_proposal,
    record_reading,
    record_risk,
    revert_proposal,
    supersede,
)
from clear.interpret.openrouter import Reply
from clear.interpret.points import BadProposal
from clear.interpret.schemas import DeriveProposal
from clear.items import Item, ItemStore
from clear.layers import Actor
from clear.migrate import migrate
from clear.stores import Store

MODEL = "z-ai/glm-5.3-flash"
OWNER = Actor("owner", "owner")
NOTE = "Meeting with Aino Virtanen in Tampere on 3.1.2027. Lasku 1 234,50 € maksetaan."
MARKER = "zebra-marker-umbrella"


@dataclass
class Db:
    conn: sqlite3.Connection
    audit_conn: sqlite3.Connection
    store: ItemStore

    @property
    def audit(self) -> AuditLog:
        return AuditLog(self.audit_conn, "worker")

    def item(self, text: str | None = NOTE, **kw: Any) -> str:
        item_id = str(uuid.uuid7())
        base: dict[str, Any] = {
            "id": item_id,
            "form": "text",
            "layer": "own",
            "layer_basis": "captured by the owner",
            "layer_confirmed": False,
            "origin": "owner",
            "actor": "owner",
            "captured_at": "2026-12-01T10:00:00Z",
            "recorded_at": "2026-12-01T10:00:05Z",
            "text": text,
            "artifact_digest": None,
            "media_type": "text/plain",
            "byte_size": len((text or "").encode()),
            "client_capture_id": None,
        }
        base.update(kw)
        self.store.insert(Item(**base))
        return item_id

    def image(self) -> str:
        digest, size = self.store.artifacts.put(io.BytesIO(b"\x89PNG made-up"), max_bytes=10**6)
        return self.item(
            None, form="image", media_type="image/png", artifact_digest=digest, byte_size=size
        )

    def count(self, table: str, item_id: str | None = None) -> int:
        sql = f"SELECT count(*) FROM {table}"  # noqa: S608 - test constant
        if item_id is None:
            return int(self.conn.execute(sql).fetchone()[0])
        return int(self.conn.execute(sql + " WHERE item_id = ?", (item_id,)).fetchone()[0])

    def status(self, proposal_id: str) -> str:
        row = self.conn.execute("SELECT status FROM proposal WHERE id = ?", (proposal_id,))
        return str(row.fetchone()[0])

    def facts(self, item_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM fact WHERE item_id = ? ORDER BY span_start", (item_id,)
        ).fetchall()

    def apply(
        self,
        item_id: str,
        p: DeriveProposal,
        *,
        source: str = NOTE,
        offset: int = 0,
        proposal_id: str | None = None,
        reading_id: str | None = None,
        chunk: int = 0,
        **kw: Any,
    ) -> tuple[str, str]:
        pid = proposal_id or str(uuid.uuid7())
        got = apply_proposal(
            self.conn,
            self.audit,
            proposal_id=pid,
            item_id=item_id,
            reading_id=reading_id,
            chunk=chunk,
            p=p,
            reply=reply(p),
            source=source,
            offset=offset,
            **kw,
        )
        return got, pid


@pytest.fixture
def db(tmp_path: Path) -> Db:
    conn = open_db(tmp_path / "holdings.db")
    migrate(conn, Store.HOLDINGS)
    audit_conn = open_db(tmp_path / "audit.db")
    migrate(audit_conn, Store.AUDIT)
    return Db(conn, audit_conn, ItemStore(conn, ArtifactStore(tmp_path / "artifacts")))


def fact(quote: str, type: str = "person", value: str | None = None, **kw: Any) -> dict[str, Any]:
    return {
        "op": "add_fact",
        "type": type,
        "value": quote if value is None else value,
        "quote": quote,
        "confidence": 0.8,
        "language": "en",
    } | kw


def risk(quote: str) -> dict[str, Any]:
    return {"op": "flag_risk", "quote": quote}


def instruction(quote: str) -> dict[str, Any]:
    return {"op": "flag_instruction_attempt", "quote": quote}


def proposal(*ops: dict[str, Any], language: str = "en") -> DeriveProposal:
    return DeriveProposal.model_validate(
        {"vocabulary": "derive/1", "language": language, "operations": list(ops)}
    )


def reply(p: DeriveProposal) -> Reply:
    return Reply(
        data=p.model_dump(), model=MODEL, provider="MadeUpHost", cost_usd=0.001, seconds=1.0
    )


GOOD = fact("Aino Virtanen")
PLACE = fact("Tampere", type="place")


# --- the spec's tests ------------------------------------------------------------------------


def test_fr_3_2_every_fact_has_its_item_and_span(db: Db) -> None:
    item = db.item()
    assert db.apply(item, proposal(GOOD, PLACE))[0] == "applied"
    rows = db.facts(item)
    assert [NOTE[r["span_start"] : r["span_end"]] for r in rows] == ["Aino Virtanen", "Tampere"]
    assert all(r["item_id"] == item for r in rows)


def test_fr_3_3_confidence_kept(db: Db) -> None:
    item = db.item()
    db.apply(item, proposal(fact("Tampere", type="place", confidence=0.37)))
    assert db.facts(item)[0]["confidence"] == pytest.approx(0.37)


def test_fr_19_11_dr_2_fact_records_model_and_time(db: Db) -> None:
    item = db.item()
    _, pid = db.apply(item, proposal(GOOD))
    row = db.facts(item)[0]
    assert row["model"] == MODEL
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", row["derived_at"])
    assert row["proposal_id"] == pid
    p = db.conn.execute("SELECT * FROM proposal WHERE id = ?", (pid,)).fetchone()
    assert (p["model"], p["provider"], p["vocabulary"]) == (MODEL, "MadeUpHost", "derive/1")


def test_con_5_11_one_bad_operation_rejects_the_whole_proposal(db: Db) -> None:
    item = db.item()
    got, pid = db.apply(item, proposal(GOOD, fact("not in the text")))
    assert got == "rejected"
    assert db.count("fact") == 0
    assert db.status(pid) == "rejected"
    reason = db.conn.execute("SELECT reason FROM proposal WHERE id = ?", (pid,)).fetchone()[0]
    assert "quote not found in the content" in reason
    assert "not in the text" not in reason  # a reason never carries content


def test_con_5_12_applying_twice_is_applying_once(db: Db) -> None:
    item = db.item()
    p = proposal(GOOD, PLACE, instruction("Tampere"))
    _, pid = db.apply(item, p)
    assert db.apply(item, p, proposal_id=pid)[0] == "applied"
    assert db.count("fact") == 2
    assert db.count("proposal") == 1
    assert db.count("item_flag") == 1
    assert db.count("change", item) == 1 + 2  # capture + one per fact


def test_con_5_12_a_stored_status_is_returned_unchanged(db: Db) -> None:
    item = db.item()
    p = proposal(GOOD)
    _, pid = db.apply(item, p)
    assert revert_proposal(db.conn, db.audit, pid, actor="owner")
    assert db.apply(item, p, proposal_id=pid)[0] == "reverted"
    assert db.count("fact") == 0


def test_con_5_13_revert_removes_exactly_its_facts(db: Db) -> None:
    item = db.item()
    _, first = db.apply(item, proposal(GOOD))
    _, second = db.apply(item, proposal(PLACE))
    assert revert_proposal(db.conn, db.audit, first, actor="owner")
    assert [r["value"] for r in db.facts(item)] == ["Tampere"]
    assert db.status(first) == "reverted"
    assert db.status(second) == "applied"
    row = db.conn.execute("SELECT reason FROM proposal WHERE id = ?", (first,)).fetchone()
    assert row[0] == "reverted by the owner"
    change = db.conn.execute(
        "SELECT * FROM change WHERE op = 'interpret.revert' AND item_id = ?", (item,)
    ).fetchone()
    assert (change["mechanism"], change["proposal_id"], change["actor"]) == ("code", first, "owner")
    state = db.conn.execute("SELECT * FROM interpret_state WHERE item_id = ?", (item,)).fetchone()
    assert (state["status"], state["reason"]) == ("done", "interpretation undone by the owner")
    assert not revert_proposal(db.conn, db.audit, first, actor="owner")  # once only


def test_con_5_14_changes_say_judgement_and_name_the_proposal(db: Db) -> None:
    item = db.item()
    _, pid = db.apply(item, proposal(GOOD, PLACE))
    rows = db.conn.execute(
        "SELECT * FROM change WHERE item_id = ? AND op = 'interpret.fact'", (item,)
    ).fetchall()
    assert len(rows) == 2
    assert {(r["mechanism"], r["proposal_id"], r["actor"]) for r in rows} == {
        ("judgement", pid, "worker")
    }


def test_review_focus_3_item_retracted_before_apply(db: Db) -> None:
    item = db.item()
    db.store.retract(item, OWNER)
    got, pid = db.apply(item, proposal(GOOD, risk("Tampere")))
    assert got == "item_gone"
    for table in ("proposal", "fact", "item_flag", "reading", "interpret_state"):
        assert db.count(table) == 0, table


def test_review_focus_5_urdu_quote_with_other_normalisation(db: Db) -> None:
    text = "یہ نوٹ کراچی میں لکھا گیا۔ Café Aurora"
    source = unicodedata.normalize("NFC", text)
    item = db.item(source)
    quote_nfd = unicodedata.normalize("NFD", "کراچی  میں\nلکھا")
    cafe_nfd = unicodedata.normalize("NFD", "Café  Aurora")  # two spaces too
    assert cafe_nfd != "Café Aurora"
    p = proposal(
        fact(quote_nfd, type="place", value="کراچی", language="ur"),
        fact(cafe_nfd, type="place", value="café aurora"),
        language="ur",
    )
    assert db.apply(item, p, source=source)[0] == "applied"
    spans = [source[r["span_start"] : r["span_end"]] for r in db.facts(item)]
    assert spans == ["کراچی میں لکھا", "Café Aurora"]


def test_review_focus_5_quote_twice_uses_occurrence(db: Db) -> None:
    text = "Pay Matti on Monday. Then call Matti again."
    item = db.item(text)
    db.apply(item, proposal(fact("Matti", occurrence=2)), source=text)
    row = db.facts(item)[0]
    assert row["span_start"] == text.rindex("Matti")
    item2 = db.item(text)
    got, _ = db.apply(item2, proposal(fact("Matti", occurrence=3)), source=text)
    assert got == "rejected"


def test_review_focus_5_near_miss_is_rejected_not_repaired(db: Db) -> None:
    item = db.item()
    got, pid = db.apply(item, proposal(fact("Aino Virtamen")))
    assert got == "rejected" and db.count("fact") == 0
    with pytest.raises(Rejected, match="quote not found in the content"):
        locate(NOTE, "aino virtanen", 1)  # case is kept


def test_fr_3_6_relative_date_needs_a_real_iso_date(db: Db) -> None:
    text = "Soita huomenna Ainolle."
    item = db.item(text)
    bad = fact("huomenna", type="date", value="tomorrow", iso_date="2026-13-01")
    assert db.apply(item, proposal(bad), source=text)[0] == "rejected"
    missing = fact("huomenna", type="date", value="tomorrow")
    assert db.apply(item, proposal(missing), source=text)[0] == "rejected"
    good = fact("huomenna", type="date", value="tomorrow", iso_date="2026-12-02")
    assert db.apply(item, proposal(good), source=text)[0] == "applied"
    assert db.facts(item)[0]["iso_date"] == "2026-12-02"


def test_code_parse_beats_model_for_finnish_amount(db: Db) -> None:
    item = db.item()
    f = fact("1 234,50 €", type="amount", value="1234.5 euros", amount="1234.5", currency="USD")
    assert db.apply(item, proposal(f))[0] == "applied"
    row = db.facts(item)[0]
    assert (row["amount"], row["currency"], row["value"]) == ("1234.50", "EUR", "1 234,50 €")


def test_reading_for_a_gone_item_is_not_written(db: Db) -> None:
    item = db.image()
    db.store.retract(item, OWNER)
    got = record_reading(
        db.conn,
        db.audit,
        item_id=item,
        kind="image-text",
        mechanism="judgement",
        text="made-up words on a sign",
        model=MODEL,
        provider="MadeUpHost",
        confidence=0.9,
        language="en",
        pages=None,
    )
    assert got is None
    assert db.count("reading") == 0 and db.count("interpret_state") == 0


def test_supersede_on_reinterpret(db: Db) -> None:
    item = db.item()
    _, old = db.apply(item, proposal(GOOD, risk("Tampere")))
    got, new = db.apply(item, proposal(PLACE), supersede_before=True)
    assert got == "applied"
    assert db.status(old) == "superseded"
    assert [r["value"] for r in db.facts(item)] == ["Tampere"]
    assert db.count("item_flag") == 1  # a risk flag never goes through reinterpretation


# --- locate ----------------------------------------------------------------------------------


def test_locate_collapses_whitespace_and_maps_back() -> None:
    source = "Pay  the\n\nrent  today"
    start, end = locate(source, "the rent", 1)
    assert source[start:end] == "the\n\nrent"


def test_locate_strips_the_quote_and_refuses_an_empty_one() -> None:
    start, end = locate("one two three", "  two ", 1)
    assert (start, end) == (4, 7)
    with pytest.raises(Rejected):
        locate("one two three", "   ", 1)


def test_locate_does_not_match_half_a_composed_letter() -> None:
    with pytest.raises(Rejected):
        locate("Café", "Cafe", 1)  # NFC makes the last letter é


def test_locate_is_linear_enough_for_a_hostile_run_of_marks() -> None:
    source = "a" + "́" * 20_000 + " end"
    with pytest.raises(Rejected):
        locate(source, "zzz", 1)
    assert locate(source, "end", 1)[1] == len(source)


# --- check: the code rules -------------------------------------------------------------------


def test_check_spans_are_absolute() -> None:
    chunk = NOTE[10:]
    got = check(proposal(fact("Tampere", type="place")), source=chunk, offset=10)
    assert NOTE[got[0].start : got[0].end] == "Tampere"


def test_check_person_value_must_be_in_its_quote() -> None:
    with pytest.raises(Rejected, match="value"):
        check(proposal(fact("Aino Virtanen", value="Liisa")), source=NOTE, offset=0)
    got = check(proposal(fact("Aino Virtanen", value="aino")), source=NOTE, offset=0)
    assert len(got) == 1


def test_check_amount_and_currency_rules() -> None:
    text = "about twelve euros"
    ok = fact("twelve euros", type="amount", value="12 EUR", amount="12.00", currency="EUR")
    assert check(proposal(ok), source=text, offset=0)
    for bad in (
        {"amount": "12,00"},
        {"amount": "1234567890123"},
        {"amount": "1.23456"},
        {"amount": None},
        {"currency": "eur"},
        {"currency": "EURO"},
    ):
        with pytest.raises(Rejected):
            check(proposal(ok | bad), source=text, offset=0)


def test_check_dates_out_of_range_are_rejected() -> None:
    text = "long ago"
    for iso in ("1899-12-31", "2101-01-01", "2026-02-29", "26-01-01", "2026-1-1"):
        with pytest.raises(Rejected):
            check(proposal(fact("long ago", type="date", iso_date=iso)), source=text, offset=0)
    oldest = fact("long ago", type="date", iso_date="1900-01-01")
    assert check(proposal(oldest), source=text, offset=0)


def test_check_duplicate_facts_are_rejected() -> None:
    with pytest.raises(Rejected, match="twice"):
        check(proposal(GOOD, GOOD), source=NOTE, offset=0)
    # the same words as two different types are two facts
    two = proposal(GOOD, fact("Aino Virtanen", type="place"))
    assert len(check(two, source=NOTE, offset=0)) == 2


def test_check_commitment_value_is_at_most_300_characters() -> None:
    long = fact("maksetaan", type="commitment", value="x" * 300)
    assert check(proposal(long), source=NOTE, offset=0)
    over = DeriveProposal.model_construct(
        vocabulary="derive/1",
        language="en",
        operations=[proposal(long).operations[0].model_copy(update={"value": "x" * 301})],
    )
    with pytest.raises(Rejected):
        check(over, source=NOTE, offset=0)


def test_check_at_most_200_operations() -> None:
    p = proposal(GOOD)
    many = DeriveProposal.model_construct(
        vocabulary="derive/1", language="en", operations=[p.operations[0]] * 201
    )
    with pytest.raises(Rejected, match="200"):
        check(many, source=NOTE, offset=0)


@pytest.mark.parametrize(
    ("quote", "iso"),
    [
        ("3.1.2027", "2027-01-03"),
        ("2027-01-03", "2027-01-03"),
        ("3 January 2027", "2027-01-03"),
        ("3. tammikuuta 2027", "2027-01-03"),
        ("15 joulukuu 2026", "2026-12-15"),
    ],
)
def test_code_parse_beats_model_for_dates(quote: str, iso: str) -> None:
    text = f"due {quote} sharp"
    f = fact(quote, type="date", value="whatever the model said", iso_date="2030-06-06")
    got = check(proposal(f), source=text, offset=0)[0].op
    assert got.op == "add_fact"
    assert (got.iso_date, got.value) == (iso, quote)


def test_code_parse_runs_before_the_date_rule() -> None:
    f = fact("3.1.2027", type="date", value="the third")  # the model left iso_date empty
    got = check(proposal(f), source=NOTE, offset=0)[0].op
    assert got.op == "add_fact" and got.iso_date == "2027-01-03"


def test_a_day_and_month_take_the_year_the_model_resolved() -> None:
    text = "Maksa 3.1. mennessä"
    f = fact("3.1.", type="date", value="Jan 3", iso_date="2027-02-09")
    got = check(proposal(f), source=text, offset=0)[0].op
    assert got.op == "add_fact" and got.iso_date == "2027-01-03"
    with pytest.raises(Rejected):
        check(proposal(fact("3.1.", type="date")), source=text, offset=0)
    with pytest.raises(Rejected):  # 30 February is no day in any year
        check(proposal(fact("30.2.", type="date", iso_date="2026-03-01")), source="30.2.", offset=0)


@pytest.mark.parametrize(
    ("quote", "amount", "currency"),
    [
        ("€1,234.50", "1234.50", "EUR"),
        ("1234.50 EUR", "1234.50", "EUR"),
        ("1 234,50 €", "1234.50", "EUR"),
        ("-12,5 €", "-12.5", "EUR"),
    ],
)
def test_code_parse_beats_model_for_amounts(quote: str, amount: str, currency: str) -> None:
    text = f"total {quote} paid"
    f = fact(quote, type="amount", value="model words", amount="9", currency="SEK")
    got = check(proposal(f), source=text, offset=0)[0].op
    assert got.op == "add_fact" and (got.amount, got.currency) == (amount, currency)


def test_an_ambiguous_amount_is_left_to_the_model() -> None:
    text = "it cost 1,234 EUR"  # 1.234 in Finnish, 1234 in English: code does not guess
    f = fact("1,234 EUR", type="amount", value="1,234 EUR", amount="1234", currency="EUR")
    got = check(proposal(f), source=text, offset=0)[0].op
    assert got.op == "add_fact" and got.amount == "1234" and got.value == "1,234 EUR"


# --- the item, its source and its readings ---------------------------------------------------


def test_a_pending_import_item_is_gone(db: Db) -> None:
    db.conn.execute(
        "INSERT INTO import_batch (id, name, layer, status, started_at, beat_at, engine) "
        "VALUES ('b1', 'made-up', 'own', 'running', 'x', 'x', 'x')"
    )
    item = db.item(import_batch_id="b1")
    assert db.apply(item, proposal(GOOD, risk("Tampere")))[0] == "item_gone"
    args: dict[str, Any] = {"kind": "pdf-text", "mechanism": "code", "text": "t", "model": None}
    args |= {"provider": None, "confidence": None, "language": None, "pages": 1}
    assert record_reading(db.conn, db.audit, item_id=item, **args) is None
    assert not record_risk(db.conn, db.audit, item_id=item, risk_quotes=("",))
    assert db.count("proposal") == db.count("reading") == db.count("item_flag") == 0


def test_a_locked_row_is_never_touched(db: Db) -> None:
    item = db.item(layer="locked")
    assert db.apply(item, proposal(GOOD))[0] == "item_gone"
    assert db.count("proposal") == 0


def test_the_source_must_be_the_items_own_text(db: Db) -> None:
    item = db.item()
    other = db.item("Aino Virtanen is someone else's note")
    with pytest.raises(ValueError, match="source"):
        db.apply(other, proposal(GOOD), source=NOTE)
    with pytest.raises(ValueError, match="source"):
        db.apply(item, proposal(GOOD), source=NOTE[5:], offset=4)
    assert db.count("proposal") == 0


def test_a_reading_is_the_source_and_belongs_to_the_item(db: Db) -> None:
    image = db.image()
    words = "Kauppa Tampere 12,00 €"
    rid = record_reading(
        db.conn,
        db.audit,
        item_id=image,
        kind="image-text",
        mechanism="judgement",
        text=words,
        model=MODEL,
        provider="MadeUpHost",
        confidence=0.9,
        language="fi",
        pages=None,
    )
    assert rid is not None
    state = db.conn.execute("SELECT step FROM interpret_state WHERE item_id = ?", (image,))
    assert state.fetchone()[0] == "derive"
    chunk = words[7:]
    got, _ = db.apply(image, proposal(PLACE), source=chunk, offset=7, reading_id=rid)
    assert got == "applied"
    row = db.facts(image)[0]
    assert (row["reading_id"], words[row["span_start"] : row["span_end"]]) == (rid, "Tampere")
    other = db.item()
    with pytest.raises(ValueError, match="reading"):
        db.apply(other, proposal(PLACE), source=chunk, offset=7, reading_id=rid)
    change = db.conn.execute(
        "SELECT mechanism FROM change WHERE op = 'interpret.reading' AND item_id = ?", (image,)
    ).fetchone()
    assert change[0] == "judgement"


def test_supersede_keeps_the_readings_it_is_told_to(db: Db) -> None:
    image = db.image()
    args: dict[str, Any] = {"kind": "image-text", "mechanism": "judgement", "model": MODEL}
    args |= {"provider": None, "confidence": 0.5, "language": "en", "pages": None}
    old = record_reading(db.conn, db.audit, item_id=image, text="Tampere old", **args)
    db.apply(image, proposal(PLACE), source="Tampere old", reading_id=old)
    new = record_reading(db.conn, db.audit, item_id=image, text="Tampere new", **args)
    got, _ = db.apply(
        image, proposal(PLACE), source="Tampere new", reading_id=new, supersede_before=True
    )
    assert got == "applied"
    rows = dict(db.conn.execute("SELECT id, superseded_at FROM reading").fetchall())
    assert rows[old] is not None and rows[new] is None
    assert [r["reading_id"] for r in db.facts(image)] == [new]


def test_supersede_needs_the_callers_transaction(db: Db) -> None:
    item = db.item()
    with pytest.raises(RuntimeError):
        supersede(db.conn, item)
    with write_tx(db.conn):
        supersede(db.conn, item)


def test_a_rejected_proposal_supersedes_nothing(db: Db) -> None:
    item = db.item()
    _, old = db.apply(item, proposal(GOOD))
    got, _ = db.apply(item, proposal(fact("nowhere")), supersede_before=True)
    assert got == "rejected"
    assert db.status(old) == "applied" and db.count("fact") == 1


def test_proposal_records_language_and_body(db: Db) -> None:
    item = db.item()
    p = proposal(GOOD, language="fi")
    _, pid = db.apply(item, p, chunk=2)
    row = db.conn.execute("SELECT * FROM proposal WHERE id = ?", (pid,)).fetchone()
    assert (row["language"], row["chunk"]) == ("fi", 2)
    assert json.loads(row["body"]) == reply(p).data


# --- a sign of risk is never lost (FR-16.8) --------------------------------------------------


def _flags(db: Db) -> list[tuple[str, str, str | None]]:
    return [
        (r["kind"], r["source"], r["proposal_id"])
        for r in db.conn.execute("SELECT * FROM item_flag ORDER BY kind")
    ]


def test_risk_is_raised_from_a_proposal_a_rule_rejects(db: Db) -> None:
    item = db.item()
    got, pid = db.apply(item, proposal(fact("not here"), risk("also not here"), instruction("x")))
    assert got == "rejected"
    assert _flags(db) == [("risk", "derive", pid)]


def test_flags_from_an_applied_proposal(db: Db) -> None:
    item = db.item()
    _, pid = db.apply(item, proposal(risk("Tampere"), instruction("Lasku")))
    assert _flags(db) == [("instruction_attempt", "derive", pid), ("risk", "derive", pid)]


def test_record_bad_proposal_keeps_the_reply_and_raises_risk(db: Db) -> None:
    item = db.item()
    raw = {"vocabulary": "derive/1", "operations": [{"op": "set_layer"}, risk(MARKER)]}
    bad = BadProposal(
        Reply(raw, MODEL, None, 0.0, 1.0), "the reply did not match derive/1 at x", (MARKER,)
    )
    pid = str(uuid.uuid7())
    args: dict[str, Any] = {"proposal_id": pid, "item_id": item, "reading_id": None, "chunk": 0}
    assert record_bad_proposal(db.conn, db.audit, bad=bad, **args) == "rejected"
    assert record_bad_proposal(db.conn, db.audit, bad=bad, **args) == "rejected"
    row = db.conn.execute("SELECT * FROM proposal WHERE id = ?", (pid,)).fetchone()
    assert (row["status"], row["reason"]) == ("rejected", bad.reason)
    assert json.loads(row["body"]) == raw
    assert _flags(db) == [("risk", "derive", pid)]
    assert db.count("fact") == 0


def test_record_risk_for_an_item_with_no_valid_proposal(db: Db) -> None:
    item = db.item()
    assert not record_risk(db.conn, db.audit, item_id=item, risk_quotes=())
    assert _flags(db) == []
    assert record_risk(db.conn, db.audit, item_id=item, risk_quotes=("",))
    assert record_risk(db.conn, db.audit, item_id=item, risk_quotes=(MARKER,))
    assert _flags(db) == [("risk", "derive", None)]


def test_revert_keeps_a_flag_another_proposal_also_raised(db: Db) -> None:
    item = db.item()
    _, first = db.apply(item, proposal(GOOD, risk("Tampere")))
    _, second = db.apply(item, proposal(PLACE, risk("Lasku")))
    assert revert_proposal(db.conn, db.audit, first, actor="owner")
    assert _flags(db) == [("risk", "derive", second)]
    assert revert_proposal(db.conn, db.audit, second, actor="owner")
    assert _flags(db) == []


def test_revert_keeps_risk_a_rejected_reply_raised(db: Db) -> None:
    item = db.item()
    _, applied = db.apply(item, proposal(GOOD, risk("Tampere")))
    _, rejected = db.apply(item, proposal(fact("nowhere"), risk("nowhere")))
    assert revert_proposal(db.conn, db.audit, applied, actor="owner")
    assert _flags(db) == [("risk", "derive", rejected)]


def test_only_an_applied_proposal_can_be_reverted(db: Db) -> None:
    item = db.item()
    _, rejected = db.apply(item, proposal(fact("nowhere")))
    assert not revert_proposal(db.conn, db.audit, rejected, actor="owner")
    assert not revert_proposal(db.conn, db.audit, str(uuid.uuid7()), actor="owner")
    assert db.status(rejected) == "rejected"


# --- the audit log holds identifiers only ----------------------------------------------------


def test_audit_lines_record_attempts_and_hold_no_content(db: Db) -> None:
    item = db.item(f"note {MARKER} Tampere")
    source = f"note {MARKER} Tampere"
    db.apply(item, proposal(fact(MARKER, type="place"), PLACE), source=source)
    db.apply(item, proposal(fact(MARKER + "x")), source=source)
    record_risk(db.conn, db.audit, item_id=item, risk_quotes=(MARKER,))
    gone = db.item()
    db.store.retract(gone, OWNER)
    db.apply(gone, proposal(GOOD))  # an attempt is recorded even when nothing is written
    rows = db.audit_conn.execute("SELECT * FROM audit ORDER BY seq").fetchall()
    ops = [(r["op"], r["item_id"]) for r in rows]
    assert ops == [
        ("interpret.apply", item),
        ("interpret.apply", item),
        ("interpret.risk", item),
        ("interpret.apply", gone),
    ]
    dump = json.dumps([dict(r) for r in rows])
    assert MARKER not in dump and "Tampere" not in dump
    assert db.audit.verify() is None


def test_a_date_in_a_known_form_that_is_no_real_day_is_rejected() -> None:
    text = "due 30.2.2027"
    f = fact("30.2.2027", type="date", iso_date="2027-03-02")  # the model's day is not used
    with pytest.raises(Rejected, match="real calendar date"):
        check(proposal(f), source=text, offset=0)
