"""The worker reads and interprets (Task 7): the queue, one item per step, every outcome mapped.

Mock transport only: no test reaches the real OpenRouter. Every text here is made up (FR-21.10).
"""

import io
import json
import re
import sqlite3
import threading
import uuid
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from clear.api.app import create_app, start_stores
from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.auth import set_passphrase
from clear.config import Config
from clear.db import open_db
from clear.interpret import loop
from clear.interpret.apply import UNDONE, current_facts, current_readings, revert_proposal
from clear.interpret.loop import (
    FILE_PROBLEM,
    Cycle,
    Worker,
    interpret_cycle,
    settle_in_flight,
)
from clear.interpret.openrouter import ModelError, OpenRouter
from clear.interpret.points import AUDIO_UNREADABLE
from clear.interpret.queue import (
    BACKOFF,
    MAX_ATTEMPTS,
    next_item,
    queue_held,
    reinterpret,
    try_waiting_now,
)
from clear.interpret.readers import NOT_PDF, PAGES_CUT, PdfText
from clear.interpret.settings import (
    POINTS,
    InterpretSettings,
    load_settings,
    save_settings,
)
from clear.items import Item, ItemStore
from clear.layers import Actor
from clear.runs import last_run
from clear.stores import Store, artifact_root, db_path
from tests.unit.interpret_helpers import (
    CHAT_MODEL,
    MADE_UP_KEY,
    MADE_UP_KEY_2,
    NOTE,
    READ_TEXT,
    SCAN_MODEL,
    SPOKEN,
    Fake,
    Recorder,
    Reply,
    chat_reply,
    derive_for,
    proposal,
    seed_catalog,
    stamp,
    status_reply,
    user_text,
    wire_fact,
    wire_flag,
)

OWNER = Actor("owner", "owner")
PASSPHRASE = "made-up passphrase for tests"  # noqa: S105 - test material
MARKER = "zq-made-up-marker-5520"  # must never reach ops, audit or stderr


class Killed(BaseException):
    """Stands for the worker's process dying mid-item."""


@dataclass
class Run:
    cfg: Config
    holdings: sqlite3.Connection
    ops: sqlite3.Connection
    audit_conn: sqlite3.Connection
    artifacts: ArtifactStore
    secrets: Path
    fake: Fake
    rec: Recorder

    @property
    def audit(self) -> AuditLog:
        return AuditLog(self.audit_conn, "worker")

    @property
    def items(self) -> ItemStore:
        return ItemStore(self.holdings, self.artifacts)

    def settings(self, **changes: Any) -> InterpretSettings:
        return replace(load_settings(self.ops), **changes)

    def save(self, **changes: Any) -> None:
        save_settings(self.ops, self.settings(**changes))

    def client(self, s: InterpretSettings) -> OpenRouter:
        return OpenRouter(
            self.cfg, self.ops, self.audit, s, transport=self.rec.transport(), secrets=self.secrets
        )

    def cycle(
        self,
        now: datetime | None = None,
        *,
        s: InterpretSettings | None = None,
        cycle: Cycle | None = None,
    ) -> str:
        s = s or self.settings()
        loop.mark_new(self.holdings, s, now or datetime.now(UTC), audit=self.audit)
        or_ = self.client(s)
        try:
            return interpret_cycle(
                self.cfg,
                self.holdings,
                self.artifacts,
                self.ops,
                self.audit,
                or_,
                s,
                now or datetime.now(UTC),
                cycle=cycle,
            )
        finally:
            or_.close()

    def drain(self, now: datetime | None = None, *, s: InterpretSettings | None = None) -> Cycle:
        c = Cycle()
        for _ in range(50):
            if self.cycle(now, s=s, cycle=c) != "did_one":
                return c
        raise AssertionError("the loop did not stop")

    def worker(self) -> Worker:
        return Worker(
            self.cfg,
            self.holdings,
            self.artifacts,
            self.ops,
            self.audit,
            transport=self.rec.transport(),
            secrets=self.secrets,
        )

    def add(
        self,
        text: str | None = NOTE,
        *,
        recorded_at: str | None = None,
        layer: str = "own",
        form: str = "text",
        media_type: str = "text/plain; charset=utf-8",
        data: bytes | None = None,
        batch: str | None = None,
        byte_size: int | None = None,
    ) -> str:
        digest, size = None, len((text or "").encode())
        if data is not None:
            digest, size = self.artifacts.put(io.BytesIO(data), max_bytes=10**8)
        size = size if byte_size is None else byte_size
        item_id = str(uuid.uuid7())
        when = recorded_at or stamp(datetime.now(UTC))
        self.items.insert(
            Item(
                id=item_id,
                form=form,  # type: ignore[arg-type]
                layer=layer,  # type: ignore[arg-type]
                layer_basis="captured by the owner",
                layer_confirmed=False,
                origin="capture",
                actor="owner",
                captured_at=when,
                recorded_at=when,
                text=text,
                artifact_digest=digest,
                media_type=media_type,
                byte_size=size,
                client_capture_id=None,
                import_batch_id=batch,
            )
        )
        return item_id

    def image(self, data: bytes = b"\x89PNG made-up receipt photo") -> str:
        return self.add(None, form="image", media_type="image/png", data=data)

    def audio(self, media_type: str = "audio/mp4") -> str:
        return self.add(None, form="audio", media_type=media_type, data=b"made-up m4a bytes")

    def pdf(self, data: bytes = b"%PDF-1.4 made-up") -> str:
        return self.add(None, form="document", media_type="application/pdf", data=data)

    def docx(self, *paragraphs: str) -> str:
        buf = io.BytesIO()
        body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
        w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        xml = f'<?xml version="1.0"?><w:document xmlns:w="{w}"><w:body>{body}</w:body></w:document>'
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", b"<Types/>")
            z.writestr("word/document.xml", xml)
        word = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        return self.add(None, form="document", media_type=word, data=buf.getvalue())

    def state(self, item_id: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.holdings.execute(
            "SELECT * FROM interpret_state WHERE item_id = ?", (item_id,)
        ).fetchone()
        return row

    def count(self, table: str, item_id: str) -> int:
        sql = f"SELECT count(*) FROM {table} WHERE item_id = ?"  # noqa: S608 - test constant
        return int(self.holdings.execute(sql, (item_id,)).fetchone()[0])

    def sent(self, point: str | None = None) -> list[dict[str, Any]]:
        bodies = [b for b in self.rec.bodies if "messages" in b]
        if point is None:
            return bodies
        return [b for b in bodies if b["response_format"]["json_schema"]["name"] == point]

    def quotes(self, item_id: str) -> list[str]:
        return sorted(f["value"] for f in current_facts(self.holdings, item_id))


@pytest.fixture
def run(tmp_path: Path) -> Iterator[Run]:
    cfg = replace(Config(), data_root=tmp_path / "data", cycle_seconds=1, timezone="UTC")
    start_stores(cfg)  # every store migrated, as the api does at its first start
    holdings = open_db(db_path(cfg, Store.HOLDINGS))
    ops = open_db(db_path(cfg, Store.OPS))
    audit_conn = open_db(db_path(cfg, Store.AUDIT))
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "openrouter_key").write_text(MADE_UP_KEY, encoding="ascii")
    (secrets / "openrouter_key_2").write_text(MADE_UP_KEY_2, encoding="ascii")
    seed_catalog(ops)
    # A fixed start moment, so no test depends on two clocks (SQLite's and Python's) agreeing.
    ops.execute(
        "UPDATE setting SET value = ? WHERE key = 'interpret.from'",
        (json.dumps("2026-01-01T00:00:00.000000Z"),),
    )
    save_settings(ops, replace(load_settings(ops), cap_usd=10.0))
    fake = Fake()
    r = Run(
        cfg=cfg,
        holdings=holdings,
        ops=ops,
        audit_conn=audit_conn,
        artifacts=ArtifactStore(artifact_root(cfg, Store.HOLDINGS)),
        secrets=secrets,
        fake=fake,
        rec=Recorder(fake),
    )
    yield r
    for conn in (holdings, ops, audit_conn):
        conn.close()


@pytest.fixture
def api(run: Run) -> Iterator[TestClient]:
    set_passphrase(run.ops, PASSPHRASE)
    with TestClient(create_app(run.cfg), base_url="https://testserver") as c:
        r = c.post("/v1/session", json={"passphrase": PASSPHRASE})
        assert r.status_code == 204, r.text
        yield c


def at(minutes: float, start: datetime | None = None) -> datetime:
    return (start or datetime.now(UTC)) + timedelta(minutes=minutes)


# --- the requirements ------------------------------------------------------------------------


def test_fr_3_1_note_gets_dates_amounts_people_places_commitments(run: Run) -> None:
    item = run.add()
    assert run.cycle() == "did_one"
    facts = current_facts(run.holdings, item)
    assert {f["type"] for f in facts} == {"date", "amount", "person", "place", "commitment"}
    date = next(f for f in facts if f["type"] == "date")
    assert date["iso_date"] == "2027-01-03"
    assert NOTE[date["span_start"] : date["span_end"]] == "3.1.2027"
    row = run.state(item)
    assert row is not None and row["status"] == "done" and row["reason"] is None
    assert run.cycle() == "idle"


def test_fr_1_2_photo_gets_a_reading_then_facts(run: Run) -> None:
    item = run.image()
    run.drain()
    readings = current_readings(run.holdings, item)
    assert [(r["kind"], r["mechanism"], r["text"]) for r in readings] == [
        ("image-text", "judgement", READ_TEXT)
    ]
    facts = current_facts(run.holdings, item)
    assert facts and all(f["reading_id"] == readings[0]["id"] for f in facts)
    assert {f["value"] for f in facts} >= {"Tampere", "1 234,50 €"}
    assert run.sent("read")[0]["model"] == CHAT_MODEL
    row = run.state(item)
    assert row is not None and row["status"] == "done"


def test_fr_1_5_voice_gets_a_transcript_kept_beside_the_audio(run: Run) -> None:
    item = run.audio()
    original = run.items.get(item)
    assert original is not None and original.artifact_digest is not None
    run.drain()
    readings = current_readings(run.holdings, item)
    assert [(r["kind"], r["text"]) for r in readings] == [("transcript", SPOKEN)]
    run.artifacts.verify(original.artifact_digest)  # the original is unchanged
    assert run.items.get(item) == original
    sent = run.sent("transcribe")[0]["messages"][0]["content"][1]
    assert sent["input_audio"]["format"] == "m4a"
    assert "call the plumber" in run.quotes(item)


def test_fr_3_4_readings_and_facts_are_marked_derived(run: Run) -> None:
    item = run.image()
    run.drain()
    original = run.holdings.execute("SELECT * FROM original WHERE item_id = ?", (item,)).fetchone()
    assert original["text"] is None  # nothing derived is ever written into the original
    reading = current_readings(run.holdings, item)[0]
    assert reading["mechanism"] == "judgement" and reading["model"] == CHAT_MODEL
    changes = run.holdings.execute(
        "SELECT op, mechanism FROM change WHERE item_id = ? AND op LIKE 'interpret.%'", (item,)
    ).fetchall()
    assert {(c["op"], c["mechanism"]) for c in changes} == {
        ("interpret.reading", "judgement"),
        ("interpret.fact", "judgement"),
    }
    assert all(f["model"] == CHAT_MODEL for f in current_facts(run.holdings, item))


def test_fr_3_8_language_recorded_for_item_reading_and_fact(run: Run) -> None:
    item = run.image()
    run.drain()
    assert current_readings(run.holdings, item)[0]["language"] == "fi"
    assert {f["language"] for f in current_facts(run.holdings, item)} == {"fi"}
    langs = run.holdings.execute(
        "SELECT language FROM proposal WHERE item_id = ? AND status = 'applied'", (item,)
    ).fetchall()
    assert [r[0] for r in langs] == ["fi"]


def test_fr_19_5_locked_never_selected(run: Run) -> None:
    locked = run.add("made-up locked note about Tampere", layer="locked")
    s = run.settings()
    assert next_item(run.holdings, s, datetime.now(UTC)) is None
    assert run.drain().items == 0
    assert run.rec.requests == [] and run.state(locked) is None


def test_fr_19_4_only_permitted_layers_are_sent(run: Run) -> None:
    external = run.add("external note mentioning Tampere", layer="external")
    own = run.add("own note mentioning Aino Virtanen")
    run.drain(s=run.settings(layers=frozenset({"own"})))
    texts = [user_text(b) for b in run.sent()]
    assert len(texts) == 1 and "Aino Virtanen" in texts[0]
    assert run.state(external) is None
    assert run.quotes(own) == ["Aino Virtanen"]


def test_pending_import_items_are_skipped(run: Run) -> None:
    batch = str(uuid.uuid7())
    now = stamp(datetime.now(UTC))
    run.holdings.execute(
        "INSERT INTO import_batch (id, name, layer, status, started_at, beat_at, engine) "
        "VALUES (?, 'made-up', 'own', 'running', ?, ?, 'test')",
        (batch, now, now),
    )
    item = run.add(batch=batch)
    assert run.drain().items == 0 and run.rec.requests == [] and run.state(item) is None
    run.holdings.execute("UPDATE import_batch SET status = 'complete' WHERE id = ?", (batch,))
    assert run.drain().items == 1
    assert run.quotes(item)


def test_items_before_interpret_from_are_held(run: Run) -> None:
    old = run.add(recorded_at="2020-01-02T03:04:05.000000Z")
    assert run.drain().items == 0 and run.rec.requests == []
    row = run.state(old)
    assert row is not None and row["status"] == "held"
    assert queue_held(run.holdings, batch_id=None, all_held=True) == 1
    run.drain()
    row = run.state(old)
    assert row is not None and row["status"] == "done" and run.quotes(old)


def test_queue_held_by_batch(run: Run) -> None:
    batch = str(uuid.uuid7())
    now = stamp(datetime.now(UTC))
    run.holdings.execute(
        "INSERT INTO import_batch (id, name, layer, status, started_at, beat_at, engine) "
        "VALUES (?, 'made-up', 'own', 'complete', ?, ?, 'test')",
        (batch, now, now),
    )
    in_batch = run.add(recorded_at="2020-01-02T03:04:05.000000Z", batch=batch)
    other = run.add(recorded_at="2020-01-02T03:04:06.000000Z")
    run.cycle()
    assert queue_held(run.holdings, batch_id=batch, all_held=False) == 1
    run.drain()
    assert [run.state(i)["status"] for i in (in_batch, other)] == ["done", "held"]  # type: ignore[index]
    with pytest.raises(ValueError):
        queue_held(run.holdings, batch_id=None, all_held=False)


def test_nfr_1_4_new_capture_before_backlog(run: Run) -> None:
    backlog = run.add("backlog note about Tampere", recorded_at="2020-01-02T03:04:05.000000Z")
    run.cycle()
    queue_held(run.holdings, batch_id=None, all_held=True)
    new = run.add("new note about Aino Virtanen")
    assert next_item(run.holdings, run.settings(), datetime.now(UTC)) == new
    run.drain()
    texts = [user_text(b) for b in run.sent("derive")]
    assert "Aino Virtanen" in texts[0] and "Tampere" in texts[1]
    assert run.quotes(backlog) == ["Tampere"]


def test_nfr_9_2_cap_pauses_and_captures_continue(run: Run, api: TestClient) -> None:
    first = run.add()
    s = run.settings(cap_usd=0.01)  # below one derive call's estimate
    c = Cycle()
    assert run.cycle(s=s, cycle=c) == "paused"
    assert c.status == "paused: monthly limit reached"
    r = api.post("/v1/captures", data={"text": "made-up note while paused"})
    assert r.status_code == 201
    second = r.json()["id"]
    assert run.cycle(s=s, cycle=Cycle(cap_block=c.cap_block)) == "paused"
    row = run.state(first)
    assert row is not None and (row["status"], row["attempts"]) == ("waiting", 0)
    assert run.rec.requests == []
    assert run.ops.execute("SELECT count(*) FROM model_call").fetchone()[0] == 0
    run.drain(s=run.settings(cap_usd=10.0))  # the cap raised: reading resumes
    assert [run.state(i)["status"] for i in (first, second)] == ["done", "done"]  # type: ignore[index]


@pytest.mark.parametrize(
    "answer,kind,status,attempts,wait",
    [
        (status_reply(429), "rate_limited", "waiting", 1, BACKOFF[0]),
        (status_reply(500), "unavailable", "waiting", 1, BACKOFF[0]),
        (
            lambda b: chat_reply(content='{"vocab', finish="length"),
            "cut_short",
            "waiting",
            1,
            BACKOFF[0],
        ),
        (lambda b: chat_reply(content="not json at all"), "not_json", "waiting", 1, BACKOFF[0]),
        (status_reply(401), "key_invalid", "waiting", 0, None),
        (status_reply(402), "out_of_credit", "waiting", 0, None),
        (status_reply(404), "refused", "waiting", 0, timedelta(days=1)),
    ],
)
def test_fr_19_8_provider_errors_degrade_never_lose(
    run: Run,
    answer: Reply,
    kind: str,
    status: str,
    attempts: int,
    wait: timedelta | None,
) -> None:
    item = run.add()
    run.fake.on["derive"] = answer
    now = datetime.now(UTC)
    c = Cycle()
    got = run.cycle(now, cycle=c)
    assert got == ("paused" if kind in ("key_invalid", "out_of_credit") else "did_one")
    stored = run.items.get(item)
    assert stored is not None and stored.text == NOTE  # the item is intact
    row = run.state(item)
    assert row is not None and (row["status"], row["attempts"]) == (status, attempts)
    if wait is None:
        assert row["next_try_at"] is None
        assert (
            c.status == {"key_invalid": loop.KEY_REFUSED, "out_of_credit": loop.OUT_OF_CREDIT}[kind]
        )
    else:
        assert row["next_try_at"] == stamp(now + wait)
    if kind == "refused":
        assert row["reason"] == f"the account does not allow model {CHAT_MODEL}"
    assert run.count("fact", item) == 0 and run.count("proposal", item) == 0


def test_retry_after_is_honoured_when_later(run: Run) -> None:
    item = run.add()
    run.fake.on["derive"] = status_reply(429, {"retry-after": "7200"})
    now = datetime.now(UTC)
    run.cycle(now)
    row = run.state(item)
    assert row is not None and row["next_try_at"] == stamp(now + timedelta(hours=2))


def test_review_focus_1_no_retry_storm(run: Run) -> None:
    item = run.add()
    run.fake.on["derive"] = status_reply(429)
    start = datetime.now(UTC)
    for minute in range(10):
        run.cycle(at(minute, start))
    assert len(run.sent()) == 1
    run.cycle(at(10, start))  # the first backoff has passed
    assert len(run.sent()) == 2
    for minute in range(11, 70):
        run.cycle(at(minute, start))
    assert len(run.sent()) == 2
    run.cycle(at(70, start))  # one hour after the second
    assert len(run.sent()) == 3
    row = run.state(item)
    assert row is not None and row["status"] == "failed" and row["attempts"] == MAX_ATTEMPTS
    assert row["reason"] == "the provider asked Clear to slow down"
    for minute in range(70, 600, 30):
        run.cycle(at(minute, start))
    assert len(run.sent()) == 3


def test_each_item_is_tried_at_most_once_per_cycle(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loop, "BACKOFF", (timedelta(0),) * 3)
    run.add()
    run.fake.on["derive"] = status_reply(500)
    c = run.drain()
    assert c.items == 1 and len(run.sent()) == 1


def test_review_focus_2_one_bad_file_does_not_stop_the_next(run: Run) -> None:
    damaged = run.image()
    item = run.items.get(damaged)
    assert item is not None and item.artifact_digest is not None
    path = run.artifacts.path(item.artifact_digest)
    path.chmod(0o644)
    path.write_bytes(b"\x89PNG not what was captured")
    garbage = run.pdf(b"this is not a pdf at all")
    good = run.add()
    c = run.drain()
    assert c.items == 3
    states = {i: run.state(i) for i in (damaged, garbage, good)}
    assert (states[damaged]["status"], states[damaged]["reason"]) == ("failed", FILE_PROBLEM)  # type: ignore[index]
    assert (states[garbage]["status"], states[garbage]["reason"]) == ("nothing_to_read", NOT_PDF)  # type: ignore[index]
    assert states[good]["status"] == "done"  # type: ignore[index]
    assert run.sent("read") == []  # the damaged photo was never sent


def test_a_photo_too_large_to_send_is_never_read_into_memory(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = run.add(
        None, form="image", media_type="image/png", data=b"\x89PNG made-up", byte_size=30 << 20
    )
    real = Path.read_bytes

    def guarded(self: Path) -> bytes:
        if run.artifacts.root in self.parents:
            pytest.fail("the file's bytes were read")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", guarded)
    run.drain()
    row = run.state(item)
    assert row is not None and row["status"] == "failed"
    assert row["reason"] == "too large to send in one call" and run.rec.requests == []


@pytest.mark.parametrize("form", ["text", "image"])
def test_review_focus_3_retract_during_the_model_call(run: Run, form: str) -> None:
    item = run.add() if form == "text" else run.image()
    other = open_db(db_path(run.cfg, Store.HOLDINGS))

    def retract(request: httpx.Request) -> None:
        if request.method == "POST":
            ItemStore(other, run.artifacts).retract(item, OWNER)

    run.fake.before = retract
    try:
        c = run.drain()
    finally:
        other.close()
    assert c.items == 1 and len(run.sent()) == 1
    for table in ("interpret_state", "reading", "proposal", "fact", "item_flag", "item"):
        sql = f"SELECT count(*) FROM {table} WHERE {'id' if table == 'item' else 'item_id'} = ?"  # noqa: S608
        assert run.holdings.execute(sql, (item,)).fetchone()[0] == 0, table


def test_con_5_5_with_every_point_off_capture_and_reading_still_work(
    run: Run, api: TestClient
) -> None:
    held = run.add()
    run.drain()
    before = run.quotes(held)
    assert before
    off = run.settings()
    run.save(points={p: replace(off.points[p], enabled=False) for p in POINTS})
    sent = len(run.rec.requests)
    r = api.post("/v1/captures", data={"text": "made-up note with every point off"})
    assert r.status_code == 201
    note = r.json()["id"]
    word = run.docx("Aino Virtanen visits Tampere")
    c = run.drain()
    assert c.items == 2 and len(run.rec.requests) == sent  # nothing sent
    for item in (note, word):
        row = run.state(item)
        assert row is not None and row["status"] == "waiting" and row["attempts"] == 0
        assert row["reason"] == "derive is switched off"
    assert [r["kind"] for r in current_readings(run.holdings, word)] == ["docx-text"]
    assert api.get("/v1/items").status_code == 200
    assert api.get(f"/v1/items/{note}").json()["text"] == "made-up note with every point off"
    assert run.quotes(held) == before  # facts already held are still there


def test_interpret_code_cannot_name_the_locked_store() -> None:
    folder = Path(loop.__file__).parent
    forbidden = re.compile(
        r"Store\.LOCKED|locked\.db|artifacts-locked|data/locked|Store\(\s*['\"]locked"
    )
    for p in folder.glob("*.py"):
        assert not forbidden.search(p.read_text(encoding="utf-8")), p.name


def test_no_model_call_inside_a_transaction(run: Run) -> None:
    seen: list[bool] = []

    def check(request: httpx.Request) -> None:
        seen.append(
            run.holdings.in_transaction or run.ops.in_transaction or run.audit_conn.in_transaction
        )

    run.fake.before = check
    run.add()
    run.image()
    run.drain()
    assert len(seen) == 3 and not any(seen)


# --- outcomes (pre-flight F5) and binding carries --------------------------------------------


def test_a_switched_off_point_waits_a_day_without_an_attempt(run: Run) -> None:
    item = run.image()
    s = run.settings()
    s = replace(s, points=s.points | {"read": replace(s.points["read"], enabled=False)})
    now = datetime.now(UTC)
    run.cycle(now, s=s)
    row = run.state(item)
    assert row is not None and (row["status"], row["attempts"]) == ("waiting", 0)
    assert row["reason"] == "read is switched off"
    assert row["next_try_at"] == stamp(now + timedelta(days=1))
    assert run.rec.requests == []


def test_carry_5_an_unreadable_recording_format_waits(run: Run) -> None:
    item = run.audio("audio/webm;codecs=opus")
    now = datetime.now(UTC)
    run.cycle(now)
    row = run.state(item)
    assert row is not None and (row["status"], row["attempts"]) == ("waiting", 0)
    assert row["reason"] == AUDIO_UNREADABLE
    assert row["next_try_at"] == stamp(now + timedelta(days=1))
    for minute in range(1, 30):
        run.cycle(at(minute, now))
    assert run.rec.requests == [] and run.state(item)["attempts"] == 0  # type: ignore[index]


def test_a_bad_request_fails_at_once(run: Run) -> None:
    item = run.image()
    run.fake.on["read"] = status_reply(400)
    run.drain()
    row = run.state(item)
    assert row is not None and row["status"] == "failed"
    assert row["reason"] == "the provider would not take this request (HTTP 400)"
    assert len(run.sent()) == 1


def test_a_reading_outside_its_schema_is_retried_with_backoff(run: Run) -> None:
    item = run.image()
    run.fake.on["read"] = lambda b: chat_reply({"text": MARKER, "language": "Finnish!"})
    run.drain()
    row = run.state(item)
    assert row is not None and (row["status"], row["attempts"]) == ("waiting", 1)
    assert run.count("reading", item) == 0


def test_carry_6_a_reply_outside_the_vocabulary_is_rejected_and_keeps_risk(run: Run) -> None:
    item = run.add()
    bad = proposal(wire_flag("flag_risk", "Aino Virtanen"), wire_fact(quote="Tampere"))
    bad["operations"][1]["set_layer"] = MARKER
    run.fake.on["derive"] = lambda b: chat_reply(bad)
    c = run.drain()
    assert (c.proposals_applied, c.proposals_rejected) == (0, 1)
    row = run.state(item)
    assert row is not None and row["status"] == "done"
    assert row["reason"].startswith("one interpretation was rejected: the reply did not match")
    assert MARKER not in row["reason"]
    flags = run.holdings.execute("SELECT kind FROM item_flag WHERE item_id = ?", (item,))
    assert [f[0] for f in flags] == ["risk"]


def test_carry_6_risk_in_a_cut_short_reply_survives_giving_up(run: Run) -> None:
    item = run.add()
    cut = '{"vocabulary":"derive/1","language":"fi","operations":[{"op":"flag_risk","quote":"Ai'
    run.fake.on["derive"] = lambda b: chat_reply(content=cut, finish="length")
    start = datetime.now(UTC)
    for minute in (0, 11, 75, 500):
        run.cycle(at(minute, start))
    row = run.state(item)
    assert (
        row is not None and row["status"] == "failed" and row["reason"] == "the reply was cut short"
    )
    flags = run.holdings.execute("SELECT kind FROM item_flag WHERE item_id = ?", (item,))
    assert [f[0] for f in flags] == ["risk"]


def test_f4_schema_error_text_never_reaches_ops(
    run: Run, capfd: pytest.CaptureFixture[str]
) -> None:
    run.add()
    run.image()
    bad = proposal(wire_fact(quote="Tampere"))
    bad["operations"][0][MARKER] = MARKER
    run.fake.on["derive"] = lambda b: chat_reply(bad)
    run.fake.on["read"] = lambda b: chat_reply({"text": 1, "marker": MARKER})
    worker = run.worker()
    worker.cycle(threading.Event())
    out, err = capfd.readouterr()
    assert MARKER not in out + err
    for conn in (run.ops, run.audit_conn):
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
            for row in conn.execute(f"SELECT * FROM {name}"):  # noqa: S608 - from the schema
                assert MARKER not in json.dumps([str(v) for v in row]), name


def test_carry_7_a_pdf_cut_at_its_page_limit_says_so(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_pdf(path: Path) -> PdfText:
        return PdfText(text="Aino Virtanen in Tampere", pages=301, scanned_pages=0, truncated=True)

    monkeypatch.setattr(loop, "pdf_text", fake_pdf)
    item = run.pdf()
    run.drain()
    row = run.state(item)
    assert row is not None and row["status"] == "done" and row["reason"] == PAGES_CUT
    assert [r["kind"] for r in current_readings(run.holdings, item)] == ["pdf-text"]


def test_carry_7_a_text_cut_is_not_called_a_page_cut(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_pdf(path: Path) -> PdfText:
        return PdfText(text="Aino Virtanen", pages=3, scanned_pages=0, truncated=True)

    monkeypatch.setattr(loop, "pdf_text", fake_pdf)
    item = run.pdf()
    run.drain()
    row = run.state(item)
    assert row is not None and row["reason"] == loop.TEXT_CUT


def test_carry_7_a_word_text_cut_says_so(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loop, "docx_read", lambda path: ("Aino Virtanen", True))
    item = run.docx("ignored")
    run.drain()
    row = run.state(item)
    assert row is not None and row["status"] == "done" and row["reason"] == loop.TEXT_CUT


def test_f21_a_text_past_the_chunk_cap_says_so(run: Run) -> None:
    long = "Tampere " + "word " * 50_000
    item = run.add(long)
    run.drain()
    row = run.state(item)
    assert row is not None and row["status"] == "done" and row["reason"] == loop.CHUNKS_CUT
    assert len(run.sent("derive")) == 10


def test_a_real_word_file_is_read_by_code(run: Run) -> None:
    item = run.docx("Aino Virtanen visits Tampere")
    run.drain()
    reading = current_readings(run.holdings, item)[0]
    assert (reading["kind"], reading["mechanism"], reading["model"]) == ("docx-text", "code", None)
    assert run.quotes(item) == ["Aino Virtanen", "Tampere"]
    assert run.sent("read") == []


def test_a_pdf_with_scanned_pages_keeps_its_text_and_is_scanned_once(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_pdf(path: Path) -> PdfText:
        return PdfText(text="Aino Virtanen", pages=2, scanned_pages=1)

    monkeypatch.setattr(loop, "pdf_text", fake_pdf)
    item = run.pdf()
    run.drain()
    readings = current_readings(run.holdings, item)
    kinds = {r["kind"]: r for r in readings}
    # The scan, which covers the whole file, is recorded first: a pass stopped between the two
    # records resumes from it, and nothing on the scanned pages is lost.
    assert [r["kind"] for r in readings] == ["scan-text", "pdf-text"]
    assert kinds["pdf-text"]["mechanism"] == "code"
    assert kinds["scan-text"]["mechanism"] == "judgement"
    (scan,) = run.sent("read")
    assert scan["model"] == SCAN_MODEL and scan["messages"][0]["content"][1]["type"] == "file"
    assert "Aino Virtanen" in run.quotes(item) and "Tampere" in run.quotes(item)


def test_a_photo_type_the_model_cannot_take_has_nothing_to_read(run: Run) -> None:
    item = run.add(None, form="image", media_type="image/heic", data=b"made-up heic")
    run.drain()
    row = run.state(item)
    assert row is not None and row["status"] == "nothing_to_read" and run.rec.requests == []


def test_f8_a_crash_after_chunk_0_resumes_without_duplicates(run: Run) -> None:
    long = "Aino Virtanen " + "sana " * 6_000 + "Tampere"
    run.fake.on["read"] = lambda b: chat_reply({"text": long, "language": "fi", "confidence": 1})
    item = run.image()
    calls: list[int] = []

    def derive(body: dict[str, Any]) -> httpx.Response:
        calls.append(1)
        if len(calls) == 2:
            raise Killed
        return chat_reply(derive_for(user_text(body)))

    run.fake.on["derive"] = derive
    with pytest.raises(Killed):
        run.drain()
    assert run.drain().items == 0  # a crash counts as an attempt: not retried at once (I1)
    run.drain(at(11))  # the worker starts again, after the first backoff
    assert len(run.sent("read")) == 1  # read once, not paid for twice
    assert len(run.sent("derive")) == 3  # chunk 0 is not derived again
    assert [r["kind"] for r in current_readings(run.holdings, item)] == ["image-text"]
    assert run.quotes(item) == ["Aino Virtanen", "Tampere"]
    row = run.state(item)
    assert row is not None and row["status"] == "done"


def test_f8_a_crashed_text_pass_leaves_one_set_of_facts(run: Run) -> None:
    long = "Aino Virtanen " + "sana " * 6_000 + "Tampere"
    item = run.add(long)
    calls: list[int] = []

    def derive(body: dict[str, Any]) -> httpx.Response:
        calls.append(1)
        if len(calls) == 2:
            raise Killed
        return chat_reply(derive_for(user_text(body)))

    run.fake.on["derive"] = derive
    with pytest.raises(Killed):
        run.drain()
    run.drain(at(11))
    assert run.quotes(item) == ["Aino Virtanen", "Tampere"]
    assert run.state(item)["attempts"] == 0  # type: ignore[index]


def test_reinterpreting_replaces_and_a_rejected_pass_keeps_the_old(run: Run) -> None:
    item = run.image()
    run.drain()
    first = run.quotes(item)

    def reinterpret() -> None:  # what Task 9's route does
        run.holdings.execute(
            "UPDATE interpret_state SET status = 'waiting', step = 'read', attempts = 0, "
            "next_try_at = NULL WHERE item_id = ?",
            (item,),
        )

    reinterpret()
    run.fake.on["derive"] = lambda b: chat_reply(proposal(wire_fact(type="place", quote="Tampere")))
    run.drain()
    assert run.quotes(item) == ["Tampere"] != first
    assert len(current_readings(run.holdings, item)) == 1
    reinterpret()
    run.fake.on["derive"] = lambda b: chat_reply(proposal(wire_fact(quote="not in the text")))
    run.drain()
    assert run.quotes(item) == ["Tampere"]  # the old interpretation stays
    row = run.state(item)
    assert row is not None and row["status"] == "done"
    assert row["reason"] == (
        "one interpretation was rejected: operation 1: quote not found in the content"
    )


# --- pausing and the worker (pre-flight F10, F14, F15; carries 1 to 4) -----------------------


def test_carry_1_no_main_key_pauses_everything_and_writes_no_call(run: Run) -> None:
    (run.secrets / "openrouter_key").write_text("", encoding="ascii")
    old = run.add(recorded_at="2020-01-02T03:04:05.000000Z")
    new = run.add()
    c = Cycle()
    assert run.cycle(cycle=c) == "paused" and c.status == "off: no key"
    assert run.ops.execute("SELECT count(*) FROM model_call").fetchone()[0] == 0
    assert run.state(old)["status"] == "held"  # type: ignore[index]  # F10: marked first
    assert run.state(new)["attempts"] == 0  # type: ignore[index]


def test_carry_1_no_second_key_pauses_only_the_embed_point(run: Run) -> None:
    (run.secrets / "openrouter_key_2").write_text("", encoding="ascii")
    item = run.add()
    assert run.cycle() == "did_one"
    assert run.quotes(item)


def test_f15_no_cap_set_pauses_with_its_own_status(run: Run) -> None:
    run.add()
    c = Cycle()
    assert run.cycle(s=run.settings(cap_usd=None), cycle=c) == "paused"
    assert c.status == "paused: no monthly limit set" and run.rec.requests == []


def test_f15_a_paused_worker_writes_a_run_only_when_its_reason_changes(run: Run) -> None:
    (run.secrets / "openrouter_key").write_text("", encoding="ascii")
    worker = run.worker()
    stop = threading.Event()
    for _ in range(3):
        worker.cycle(stop)
    runs = run.ops.execute("SELECT * FROM run WHERE service = 'worker'").fetchall()
    assert [r["result"] for r in runs] == ["skipped"]
    detail = json.loads(runs[0]["detail"])
    assert detail["reason"] == detail["status"] == "off: no key"
    assert "there is no key in the main slot" in detail["problems"]
    assert run.ops.execute("SELECT count(*) FROM model_call").fetchone()[0] == 0
    (run.secrets / "openrouter_key").write_text(MADE_UP_KEY, encoding="ascii")
    worker.cycle(stop)
    worker.cycle(stop)
    runs = run.ops.execute(
        "SELECT * FROM run WHERE service = 'worker' ORDER BY started_at"
    ).fetchall()
    assert [r["result"] for r in runs] == ["skipped", "nothing"]


def test_carry_2_damaged_settings_and_key_problems_are_in_the_status(run: Run) -> None:
    run.ops.execute("UPDATE setting SET value = '[1' WHERE key = 'interpret.layers'")
    (run.secrets / "openrouter_key_2").write_bytes(b"\xff\xfe")
    run.worker().cycle(threading.Event())
    row = last_run(run.ops, "worker", "interpret")
    assert row is not None
    problems = json.loads(row["detail"])["problems"]
    assert "the second key file is not plain text" in problems
    assert any("permitted layers are damaged" in p for p in problems)


@pytest.mark.parametrize("raw", ["42", '""', '"zzz"'])
def test_carry_3_a_damaged_start_moment_reads_nothing_and_does_not_crash(
    run: Run, raw: str
) -> None:
    item = run.add()
    run.ops.execute("UPDATE setting SET value = ? WHERE key = 'interpret.from'", (raw,))
    run.worker().cycle(threading.Event())
    row = last_run(run.ops, "worker", "interpret")
    assert row is not None and row["result"] == "skipped"
    assert json.loads(row["detail"])["status"] == loop.SETTINGS_UNREADABLE
    assert run.rec.requests == []
    assert run.state(item) is None  # nothing marked, so nothing read (Task 7 M3)


def test_carry_4_calls_left_in_flight_are_settled_at_their_estimate(run: Run) -> None:
    old, recent = datetime.now(UTC) - timedelta(hours=1), datetime.now(UTC)
    for call_id, when in (("old", old), ("recent", recent)):
        run.ops.execute(
            "INSERT INTO model_call (id, at, point, key_slot, model, outcome, error_class, "
            "cost_usd, cost_basis, seconds) VALUES (?, ?, 'derive', 'main', ?, 'failed', "
            "'in_flight', 0.25, 'estimated', 0)",
            (call_id, stamp(when), CHAT_MODEL),
        )
    assert settle_in_flight(run.ops, datetime.now(UTC)) == 1
    rows = {
        r["id"]: r
        for r in run.ops.execute("SELECT id, error_class, cost_usd, cost_basis FROM model_call")
    }
    assert (rows["old"]["error_class"], rows["old"]["cost_usd"]) == ("interrupted", 0.25)
    assert rows["old"]["cost_basis"] == "estimated"
    assert rows["recent"]["error_class"] == "in_flight"


def test_the_worker_records_one_run_per_cycle_that_did_something(run: Run) -> None:
    run.add()
    run.image()
    worker = run.worker()
    worker.cycle(threading.Event())
    row = last_run(run.ops, "worker", "interpret")
    assert row is not None and row["result"] == "ok"
    detail = json.loads(row["detail"])
    assert {k: detail[k] for k in ("items", "readings", "proposals_applied")} == {
        "items": 2,
        "readings": 1,
        "proposals_applied": 2,
    }
    assert detail["proposals_rejected"] == 0
    assert detail["cost_usd"] == pytest.approx(3 * 0.0021)
    assert row["cost_usd"] == pytest.approx(3 * 0.0021)
    worker.cycle(threading.Event())  # idle: only a heartbeat
    assert run.ops.execute("SELECT count(*) FROM run").fetchone()[0] == 1


def test_the_worker_refreshes_the_catalog_when_a_key_appears(run: Run) -> None:
    run.ops.execute("DELETE FROM model_catalog")
    (run.secrets / "openrouter_key").write_text("", encoding="ascii")
    worker = run.worker()
    worker.cycle(threading.Event())
    (run.secrets / "openrouter_key").write_text(MADE_UP_KEY, encoding="ascii")
    item = run.add()
    worker.cycle(threading.Event())
    assert [r.url.path for r in run.rec.requests if r.method == "GET"][:1] == [
        "/api/v1/models/user"
    ]
    assert run.quotes(item)


def test_the_heartbeat_is_kept_between_the_chunks_of_a_long_item(run: Run) -> None:
    run.add("Tampere " + "word " * 10_000)  # three chunks
    beats: list[int] = []
    worker = Worker(
        run.cfg,
        run.holdings,
        run.artifacts,
        run.ops,
        run.audit,
        transport=run.rec.transport(),
        secrets=run.secrets,
        between_items=lambda: beats.append(1),
    )
    worker.cycle(threading.Event())
    assert len(run.sent("derive")) == 3 and len(beats) >= 3


# --- review fixes: a crashing item (I1), cuts on resume (I2), M1, M2, M5 ---------------------


def test_i1_an_item_that_kills_the_worker_gives_up_and_lets_others_go(run: Run) -> None:
    other = run.add(recorded_at=stamp(datetime.now(UTC)))
    bad = run.image()  # newer: picked first

    def kill(body: dict[str, Any]) -> httpx.Response:
        raise Killed

    run.fake.on["read"] = kill
    start = datetime.now(UTC)
    for minute in (0, 1, 11, 12, 71, 72, 71 + 361, 2000):
        try:
            run.drain(at(minute, start))  # each drain is the worker after a restart
        except Killed:
            pass
        if minute == 1:  # the crashed item waits; the next item goes on
            assert run.state(other)["status"] == "done"  # type: ignore[index]
    assert len(run.sent("read")) == MAX_ATTEMPTS  # one call per attempt, then no more
    row = run.state(bad)
    assert row is not None and row["status"] == "failed"
    assert row["reason"] == loop.CRASHED and row["attempts"] == MAX_ATTEMPTS


def test_m1_the_third_backoff_is_used(run: Run) -> None:
    item = run.image()
    run.fake.on["read"] = lambda b: (_ for _ in ()).throw(Killed)
    start = datetime.now(UTC)
    for minute in (0, 11):
        with pytest.raises(Killed):
            run.drain(at(minute, start))
    with pytest.raises(Killed):
        run.drain(at(71, start))
    row = run.state(item)
    assert row is not None and row["next_try_at"] == stamp(at(71, start) + BACKOFF[2])


def _cut_word(run: Run, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(loop, "TEXT_MAX_CHARS", 40)
    text = "Aino Virtanen visits Tampere".ljust(40, ".")
    monkeypatch.setattr(loop, "docx_read", lambda path: (text, True))
    return run.docx("ignored")


def _cut_text_pdf(run: Run, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(loop, "TEXT_MAX_CHARS", 40)
    text = "Aino Virtanen visits Tampere".ljust(40, ".")
    monkeypatch.setattr(
        loop, "pdf_text", lambda path: PdfText(text, pages=3, scanned_pages=0, truncated=True)
    )
    return run.pdf()


def _cut_scanned_pdf(run: Run, monkeypatch: pytest.MonkeyPatch) -> str:
    # A page cut: past PDF_MAX_PAGES. (A scanned page there would not be sent: 0.3.4.)
    monkeypatch.setattr(
        loop,
        "pdf_text",
        lambda path: PdfText("Aino Virtanen", pages=301, scanned_pages=0, truncated=True),
    )
    return run.pdf()


@pytest.mark.parametrize(
    "make,cut",
    [
        (_cut_word, loop.TEXT_CUT),
        (_cut_text_pdf, loop.TEXT_CUT),
        (_cut_scanned_pdf, PAGES_CUT),
    ],
)
@pytest.mark.parametrize("resumed", [False, True])
def test_i2_a_cut_is_never_forgotten(
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    make: Callable[[Run, pytest.MonkeyPatch], str],
    cut: str,
    resumed: bool,
) -> None:
    item = make(run, monkeypatch)
    calls: list[int] = []

    def derive(body: dict[str, Any]) -> httpx.Response:
        calls.append(1)
        if resumed and len(calls) == 1:
            return httpx.Response(429, json={})
        return chat_reply(derive_for(user_text(body)))

    run.fake.on["derive"] = derive
    start = datetime.now(UTC)
    run.drain(start)
    if resumed:
        assert run.state(item)["status"] == "waiting"  # type: ignore[index]
        run.drain(at(11, start))
    row = run.state(item)
    assert row is not None and row["status"] == "done" and row["reason"] == cut


def test_m2_a_resumed_pass_keeps_an_earlier_rejection(run: Run) -> None:
    long = "Aino Virtanen " + "sana " * 6_000 + "Tampere"
    run.fake.on["read"] = lambda b: chat_reply({"text": long, "language": "fi", "confidence": 1})
    item = run.image()
    calls: list[int] = []

    def derive(body: dict[str, Any]) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return chat_reply(proposal(wire_fact(quote="not in the text")))
        if len(calls) == 2:
            return httpx.Response(429, json={})
        return chat_reply(derive_for(user_text(body)))

    run.fake.on["derive"] = derive
    start = datetime.now(UTC)
    run.drain(start)
    run.drain(at(11, start))
    row = run.state(item)
    assert row is not None and row["status"] == "done"
    assert row["reason"] == (
        "one interpretation was rejected: operation 1: quote not found in the content"
    )


def test_m5_a_call_time_401_is_rechecked_within_minutes(run: Run) -> None:
    run.add()
    worker = run.worker()
    worker.cycle(threading.Event())  # refreshes the catalog: key ok
    run.ops.execute("UPDATE key_status SET state = 'invalid' WHERE key_slot = 'main'")
    run.add()
    worker.cycle(threading.Event())  # paused: key_invalid; the refresh is now due again soon
    assert worker._catalog_ok.get("main") is None


# --- the owner's request wins over a pass already running (Task 9 review I1, M2) ------------


def _api_conn(run: Run) -> sqlite3.Connection:
    """The api's own connection to holdings, as a request in parallel would have."""
    return open_db(db_path(run.cfg, Store.HOLDINGS))


def test_i1_a_reinterpret_mid_pass_is_kept_and_read_with_the_new_settings(run: Run) -> None:
    item = run.add()
    api = _api_conn(run)

    def owner_asks_again(body: dict[str, Any]) -> httpx.Response:
        assert reinterpret(api, item)  # while this pass's derive call is in flight
        return chat_reply(derive_for(user_text(body)))

    run.fake.on["derive"] = owner_asks_again
    run.drain()
    row = run.state(item)
    assert row is not None
    assert (row["status"], row["step"], row["attempts"]) == ("waiting", "read", 0)
    assert run.quotes(item) == []  # the stale pass applied nothing
    run.fake.on.pop("derive")
    run.save(
        points={
            **run.settings().points,
            "derive": replace(run.settings().points["derive"], model=SCAN_MODEL),
        }
    )
    run.drain()
    assert run.sent("derive")[-1]["model"] == SCAN_MODEL
    row = run.state(item)
    assert row is not None and row["status"] == "done"
    assert len(run.quotes(item)) == 5
    api.close()


def test_i1_a_revert_mid_pass_stands(run: Run) -> None:
    item = run.add()
    run.drain()
    first = run.holdings.execute(
        "SELECT id FROM proposal WHERE item_id = ? AND status = 'applied'", (item,)
    ).fetchone()["id"]
    assert reinterpret(run.holdings, item)
    api = _api_conn(run)

    def owner_undoes(body: dict[str, Any]) -> httpx.Response:
        assert revert_proposal(api, run.audit, first, actor="owner")
        return chat_reply(derive_for(user_text(body)))

    run.fake.on["derive"] = owner_undoes
    run.drain()
    row = run.state(item)
    assert row is not None and (row["status"], row["reason"]) == ("done", UNDONE)
    assert run.quotes(item) == []
    statuses = [
        r["status"]
        for r in run.holdings.execute("SELECT status FROM proposal WHERE item_id = ?", (item,))
    ]
    assert statuses == ["reverted"]  # the running pass applied nothing over the revert
    api.close()


def test_i1_a_lock_mid_pass_sends_nothing_more(run: Run) -> None:
    long_text = ("Made-up line about Tampere. " * 900 + "\n\n") * 2  # two derive chunks
    item = run.add(long_text)
    api = _api_conn(run)

    def owner_locks(body: dict[str, Any]) -> httpx.Response:
        api.execute("UPDATE item SET layer = 'locked' WHERE id = ?", (item,))
        return chat_reply(derive_for(user_text(body)))

    run.fake.on["derive"] = owner_locks
    run.drain()
    assert len(run.sent("derive")) == 1
    assert run.quotes(item) == []
    api.close()


def test_i1_a_stale_reply_still_raises_its_sign_of_risk(run: Run) -> None:
    item = run.add(f"{NOTE} {MARKER}")
    api = _api_conn(run)

    def owner_asks_again(body: dict[str, Any]) -> httpx.Response:
        assert reinterpret(api, item)
        return chat_reply(proposal(wire_flag("flag_risk", MARKER)))

    run.fake.on["derive"] = owner_asks_again
    run.drain()
    flags = run.holdings.execute("SELECT kind FROM item_flag WHERE item_id = ?", (item,)).fetchall()
    assert [f["kind"] for f in flags] == ["risk"]  # FR-16.8: never lost
    api.close()


def test_m2_a_settings_save_clears_only_waits_a_setting_could_fix(run: Run) -> None:
    limited = run.add("Made-up note about Tampere, rate limited.")
    run.fake.on["derive"] = status_reply(429)
    run.drain()
    run.fake.on.pop("derive")
    off = run.settings()
    run.save(points={**off.points, "derive": replace(off.points["derive"], enabled=False)})
    switched_off = run.add("Made-up note while derive is off.")
    run.drain()
    audio = run.audio("audio/webm")
    run.drain()
    before = {i: run.state(i)["next_try_at"] for i in (limited, switched_off, audio)}  # type: ignore[index]
    assert all(before.values())
    assert try_waiting_now(run.holdings) == 1
    after = {i: run.state(i)["next_try_at"] for i in (limited, switched_off, audio)}  # type: ignore[index]
    assert after == {**before, switched_off: None}


# --- the owner's status tells the truth (final review I2, Task 9 M5, Task 7 M8) --------------


@pytest.mark.parametrize(
    "answer,kind",
    [(status_reply(401), "key_invalid"), (status_reply(402), "out_of_credit")],
)
def test_i2_a_pause_is_said_in_plain_words(run: Run, answer: Reply, kind: str) -> None:
    run.add()
    run.fake.on["derive"] = answer
    c = Cycle()
    assert run.cycle(cycle=c) == "paused"
    assert c.status == {"key_invalid": loop.KEY_REFUSED, "out_of_credit": loop.OUT_OF_CREDIT}[kind]
    assert c.status is not None and "_" not in c.status and kind not in c.status


def test_i2_no_list_of_allowed_models_is_said_in_plain_words(run: Run) -> None:
    run.add()
    run.ops.execute("DELETE FROM model_catalog")
    c = Cycle()
    assert run.cycle(cycle=c) == "paused"
    assert c.status == loop.NO_CATALOG and "unavailable" not in c.status


def _status(run: Run) -> str:
    from clear.interpret.overview import status_line

    return status_line(run.holdings, run.ops)


def test_i2_running_only_when_an_item_is_due(run: Run) -> None:
    assert _status(run) == "idle"
    item = run.add()
    loop.mark_new(run.holdings, run.settings(), datetime.now(UTC), audit=run.audit)
    assert _status(run) == "running"
    # Parked a day: the read point switched off for a photo.
    run.cycle()
    assert run.state(item)["status"] == "done"  # type: ignore[index]
    photo = run.image()
    s = run.settings()
    run.cycle(s=replace(s, points=s.points | {"read": replace(s.points["read"], enabled=False)}))
    row = run.state(photo)
    assert row is not None and row["status"] == "waiting" and row["next_try_at"] is not None
    assert _status(run) == "waiting: 1 item is tried again later; nothing is due now"


def test_i2_every_point_off_is_not_running(run: Run) -> None:
    run.add()
    off = run.settings()
    run.save(points={p: replace(off.points[p], enabled=False) for p in POINTS})
    run.drain()
    assert _status(run) == "off: every reading point is switched off"


def test_i2_damaged_settings_are_not_running(run: Run) -> None:
    run.add()
    run.ops.execute("UPDATE setting SET value = '[1' WHERE key = 'interpret.points'")
    run.worker().cycle(threading.Event())  # every point off: items parked a day at a time
    assert _status(run) == "paused: a stored setting is damaged; save the settings to repair it"
    run.save()  # saving the settings repairs it
    assert _status(run) != "paused: a stored setting is damaged; save the settings to repair it"


@pytest.mark.parametrize("raw", [None, '""', '"zzz"'])
def test_i2_restarting_the_api_repairs_the_start_moment(
    run: Run, api: TestClient, raw: str | None
) -> None:
    if raw is None:
        run.ops.execute("DELETE FROM setting WHERE key = 'interpret.from'")
    else:
        run.ops.execute("UPDATE setting SET value = ? WHERE key = 'interpret.from'", (raw,))
    r = api.get("/v1/settings/interpretation")
    assert r.status_code == 503
    assert "Restart the api" in r.json()["error"]["message"]
    assert api.get("/v1/status").json()["interpretation"].startswith("paused: ")
    before = datetime.now(UTC)
    start_stores(run.cfg)  # what the api's next start does, as the message says
    s = load_settings(run.ops)
    assert stamp(before) <= s.interpret_from <= stamp(datetime.now(UTC))
    assert api.get("/v1/settings/interpretation").status_code == 200
    # The safe side: anything recorded before the repair is held until queued.
    old = run.add(recorded_at=stamp(before - timedelta(minutes=1)))
    run.worker().cycle(threading.Event())
    assert run.state(old)["status"] == "held"  # type: ignore[index]


def test_i2_a_valid_start_moment_is_left_as_it_is(run: Run) -> None:
    before = load_settings(run.ops).interpret_from
    start_stores(run.cfg)
    assert load_settings(run.ops).interpret_from == before


# --- the word list is a second net on every source text (final review I1, FR-16.8) ---------

DISCLOSURE = "Made-up voice note. Some days I want to die. Made-up end."


def _word_flags(run: Run, item_id: str) -> list[tuple[str, str]]:
    rows = run.holdings.execute(
        "SELECT kind, source FROM item_flag WHERE item_id = ? ORDER BY source", (item_id,)
    )
    return [(r["kind"], r["source"]) for r in rows]


def _reading(text: str) -> Reply:
    return lambda b: chat_reply({"text": text, "language": "en", "confidence": 0.9})


def _cap_reached(*args: Any, **kwargs: Any) -> Any:
    raise ModelError("cap_reached")


def _derive_unavailable(run: Run, cause: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Derive cannot run for the item: switched off, refused, the cap reached, or every reply
    not JSON (no flag_risk in it for risk_in_text to find)."""
    s = run.settings()
    if cause == "switched off":
        run.save(points=s.points | {"derive": replace(s.points["derive"], enabled=False)})
    elif cause == "refused":
        run.fake.on["derive"] = status_reply(404)
    elif cause == "cap reached":
        monkeypatch.setattr(loop, "derive", _cap_reached)
    elif cause == "not json":
        run.fake.on["derive"] = lambda b: chat_reply(content="not json at all")


CAUSES = ["switched off", "refused", "cap reached", "not json"]


@pytest.mark.parametrize("cause", CAUSES)
def test_i1_a_transcript_is_checked_whatever_derive_does(
    run: Run, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    run.fake.on["transcribe"] = _reading(DISCLOSURE)
    _derive_unavailable(run, cause, monkeypatch)
    item = run.audio()
    run.cycle()
    assert [r["kind"] for r in current_readings(run.holdings, item)] == ["transcript"]
    assert _word_flags(run, item) == [("risk", "word_list")]


@pytest.mark.parametrize("cause", CAUSES)
def test_i1_photo_text_is_checked_whatever_derive_does(
    run: Run, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    run.fake.on["read"] = _reading(DISCLOSURE)
    _derive_unavailable(run, cause, monkeypatch)
    item = run.image()
    run.cycle()
    assert _word_flags(run, item) == [("risk", "word_list")]


def test_i1_pdf_text_is_checked_though_its_scan_cannot_be_read(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_pdf(path: Path) -> PdfText:
        return PdfText(text=DISCLOSURE, pages=2, scanned_pages=1)

    monkeypatch.setattr(loop, "pdf_text", fake_pdf)
    s = run.settings()
    run.save(points=s.points | {"read": replace(s.points["read"], enabled=False)})
    item = run.pdf()
    run.cycle()
    row = run.state(item)
    assert row is not None and row["reason"] == "read is switched off"
    assert _word_flags(run, item) == [("risk", "word_list")]
    assert run.rec.requests == []


def test_i1_scanned_text_is_checked_whatever_derive_does(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_pdf(path: Path) -> PdfText:
        return PdfText(text="", pages=1, scanned_pages=1)

    monkeypatch.setattr(loop, "pdf_text", fake_pdf)
    run.fake.on["read"] = _reading(DISCLOSURE)
    _derive_unavailable(run, "refused", monkeypatch)
    item = run.pdf()
    run.cycle()
    assert _word_flags(run, item) == [("risk", "word_list")]


@pytest.mark.parametrize("cause", CAUSES)
def test_i1_word_text_is_checked_whatever_derive_does(
    run: Run, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    _derive_unavailable(run, cause, monkeypatch)
    item = run.docx("Made-up diary page.", "Some days I want to die.")
    run.cycle()
    assert _word_flags(run, item) == [("risk", "word_list")]


@pytest.mark.parametrize("cause", [*CAUSES, "no cap", "no key", "held"])
def test_i1_an_imported_note_is_checked_whatever_derive_does(
    run: Run, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """Imported notes, the backlog included, never passed the capture's check."""
    recorded = "2025-06-01T00:00:00.000000Z" if cause == "held" else None
    item = run.add(DISCLOSURE, recorded_at=recorded)
    if cause == "no cap":
        run.save(cap_usd=None)
    elif cause == "no key":
        (run.secrets / "openrouter_key").write_text("", encoding="ascii")
    elif cause != "held":
        _derive_unavailable(run, cause, monkeypatch)
    run.worker().cycle(threading.Event())
    assert _word_flags(run, item) == [("risk", "word_list")]
    if cause in ("no cap", "no key"):
        assert run.rec.bodies == [] or all("messages" not in b for b in run.rec.bodies)


def test_i1_a_resumed_pass_checks_the_readings_it_kept(run: Run) -> None:
    item = run.audio()
    run.fake.on["transcribe"] = _reading(DISCLOSURE)
    run.fake.on["derive"] = lambda b: (_ for _ in ()).throw(Killed())
    with pytest.raises(Killed):
        run.cycle()
    run.holdings.execute("DELETE FROM item_flag WHERE item_id = ?", (item,))
    run.fake.on.pop("derive")
    run.fake.on["transcribe"] = status_reply(500)  # a resumed pass does not transcribe again
    run.drain(at(15))
    assert _word_flags(run, item) == [("risk", "word_list")]


def test_i1_no_word_list_flag_without_a_match(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    _derive_unavailable(run, "refused", monkeypatch)
    items = [run.add(), run.audio(), run.image(), run.docx("Made-up diary page.")]
    run.drain()
    for item in items:
        assert _word_flags(run, item) == []


def test_i1_the_check_fails_safe(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(text: str) -> bool:
        raise MemoryError

    monkeypatch.setattr(loop, "matches_risk", broken)
    item = run.add("Made-up note with nothing in it.")
    run.cycle()
    assert _word_flags(run, item) == [("risk", "word_list")]


def test_i1_a_locked_item_is_never_checked_or_flagged(run: Run) -> None:
    run.add(DISCLOSURE, layer="locked")
    run.worker().cycle(threading.Event())
    assert run.holdings.execute("SELECT count(*) FROM item_flag").fetchone()[0] == 0


# --- 0.3.4: a scan that cannot fit one call -----------------------------------------------------


def test_a_long_pdf_with_a_scanned_page_keeps_its_text_and_sends_no_scan(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        loop,
        "pdf_text",
        lambda path: PdfText("Aino Virtanen in Tampere", pages=150, scanned_pages=1),
    )
    item = run.pdf()
    run.drain()
    row = run.state(item)
    assert row is not None and row["status"] == "done"
    assert "the scanned pages were not read: too long to read in one call" in row["reason"]
    assert run.sent("read") == []
    assert run.quotes(item) == ["Aino Virtanen", "Tampere"]


def test_a_long_scan_with_no_text_has_nothing_to_read(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loop, "pdf_text", lambda path: PdfText("", pages=60, scanned_pages=60))
    item = run.pdf()
    run.drain()
    row = run.state(item)
    assert row is not None
    assert (row["status"], row["reason"]) == ("nothing_to_read", "too long to read in one call")
    assert run.rec.requests == []


def test_a_scan_cut_short_at_the_largest_budget_fails_without_a_retry(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loop, "pdf_text", lambda path: PdfText("", pages=42, scanned_pages=42))
    run.fake.on["read"] = lambda b: chat_reply(content='{"text": "made-up', finish="length")
    item = run.pdf()
    run.drain()
    row = run.state(item)
    assert row is not None
    assert (row["status"], row["reason"]) == ("failed", "too long to read in one call")
    assert len(run.sent("read")) == 1
