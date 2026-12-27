"""`interpret estimate`: what reading a set of items would take and cost. Sends nothing.

Every text and file here is made up (FR-21.10)."""

import io
import json
import sqlite3
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from clear.api.app import start_stores
from clear.artifacts import ArtifactStore
from clear.config import Config
from clear.db import open_db
from clear.interpret import estimate as est
from clear.interpret import prompts
from clear.interpret.catalog import allowed
from clear.interpret.points import DERIVE_MAX_TOKENS, READING_MAX_TOKENS
from clear.interpret.readers import NotReadable, PdfText
from clear.interpret.settings import load_settings, save_settings
from clear.interpret.spend import CHARS_PER_TOKEN, estimate_usd
from clear.items import Item, ItemStore
from clear.stores import Store, artifact_root, db_path
from tests.unit.interpret_helpers import (
    CHAT_MODEL,
    NOTE,
    SCAN_MODEL,
    Fake,
    Recorder,
    seed_catalog,
)

BEFORE = "2025-06-01T00:00:00.000000Z"  # before interpretation started: held
AFTER = "2026-06-01T00:00:00.000000Z"  # after: waiting
START = "2026-01-01T00:00:00.000000Z"


@dataclass
class Env:
    cfg: Config
    holdings: sqlite3.Connection
    ops: sqlite3.Connection
    artifacts: ArtifactStore

    def add(
        self,
        text: str | None = NOTE,
        *,
        recorded_at: str = AFTER,
        form: str = "text",
        media_type: str = "text/plain; charset=utf-8",
        data: bytes | None = None,
        layer: str = "own",
        batch: str | None = None,
    ) -> str:
        digest, size = None, len((text or "").encode())
        if data is not None:
            digest, size = self.artifacts.put(io.BytesIO(data), max_bytes=10**8)
        item_id = str(uuid.uuid7())
        ItemStore(self.holdings, self.artifacts).insert(
            Item(
                id=item_id,
                form=form,  # type: ignore[arg-type]
                layer=layer,  # type: ignore[arg-type]
                layer_basis="captured by the owner",
                layer_confirmed=False,
                origin="capture",
                actor="owner",
                captured_at=recorded_at,
                recorded_at=recorded_at,
                text=text,
                artifact_digest=digest,
                media_type=media_type,
                byte_size=size,
                client_capture_id=None,
                import_batch_id=batch,
            )
        )
        return item_id

    def run(self, *, held: bool = False, batch_id: str | None = None) -> est.Estimate:
        return est.estimate(self.holdings, self.artifacts, self.ops, held=held, batch_id=batch_id)


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    cfg = replace(Config(), data_root=tmp_path / "data", timezone="UTC")
    start_stores(cfg)
    holdings = open_db(db_path(cfg, Store.HOLDINGS))
    ops = open_db(db_path(cfg, Store.OPS))
    seed_catalog(ops)
    ops.execute("UPDATE setting SET value = ? WHERE key = 'interpret.from'", (json.dumps(START),))
    save_settings(ops, replace(load_settings(ops), cap_usd=10.0))
    yield Env(cfg, holdings, ops, ArtifactStore(artifact_root(cfg, Store.HOLDINGS)))
    holdings.close()
    ops.close()


@pytest.fixture
def transport() -> Recorder:
    return Recorder(Fake())


def _row(env: Env, model: str) -> sqlite3.Row:
    row = allowed(env.ops, "main", model)
    assert row is not None
    return row


def _derive_usd(env: Env, text: str, captured_at: str = AFTER) -> float:
    chars = len(prompts.DERIVE_PROMPT) + len(prompts.derive_user(text, captured_at))
    return estimate_usd(
        _row(env, CHAT_MODEL),
        input_chars=chars,
        images=0,
        audio_bytes=0,
        max_tokens=DERIVE_MAX_TOKENS,
    )


def test_a_note_costs_one_derive_call(env: Env) -> None:
    env.add()
    e = env.run()
    assert (e.items, e.by_plan, e.characters, e.calls) == (1, {"derive_text": 1}, len(NOTE), 1)
    assert e.usd_high == pytest.approx(_derive_usd(env, NOTE))
    assert e.usd_low == pytest.approx(e.usd_high / 3)
    assert e.unpriced == ()


def test_estimate_counts_by_plan_pages_images_and_audio(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(est, "pdf_text", lambda path: PdfText("made-up text", 12, 4))
    env.add()
    env.add(None, form="image", media_type="image/png", data=b"\x89PNG made-up photo")
    env.add(None, form="audio", media_type="audio/mp4", data=b"made-up m4a bytes" * 10)
    env.add(None, form="document", media_type="application/pdf", data=b"%PDF-1.4 made-up")
    env.add(None, form="file", media_type="application/octet-stream", data=b"made-up blob")
    env.add("Made-up locked-layer note", layer="locked")  # never counted
    e = env.run()
    assert e.items == 5
    assert e.by_plan == {
        "derive_text": 1,
        "read_image": 1,
        "transcribe": 1,
        "pdf": 1,
        "nothing": 1,
    }
    assert (e.pdf_pages, e.scanned_pages, e.images, e.audio_bytes) == (12, 4, 1, 170)
    assert e.characters == len(NOTE) + len("made-up text")
    # note derive; photo read + derive; audio transcribe + derive; pdf scan + derive of text +
    # the derive chunks of the scan's reading (12 pages: 18,000 tokens, 54,000 characters, 3).
    assert e.calls == 1 + 2 + 2 + (1 + 1 + 3)
    scan = estimate_usd(
        _row(env, SCAN_MODEL),
        input_chars=len(prompts.reading_text(prompts.READ_PROMPT, "document")),
        images=12,
        audio_bytes=0,
        max_tokens=18_000,
    )
    assert e.usd_high > scan + _derive_usd(env, NOTE)
    assert e.usd_low == pytest.approx(e.usd_high / 3)


def test_a_reading_is_priced_as_a_full_derive_chunk(env: Env) -> None:
    env.add(None, form="image", media_type="image/png", data=b"\x89PNG made-up photo")
    e = env.run()
    read = estimate_usd(
        _row(env, CHAT_MODEL),
        input_chars=len(prompts.reading_text(prompts.READ_PROMPT, "image")),
        images=1,
        audio_bytes=0,
        max_tokens=READING_MAX_TOKENS,
    )
    derive = _derive_usd(env, "x" * (READING_MAX_TOKENS * CHARS_PER_TOKEN), captured_at=AFTER)
    assert e.usd_high == pytest.approx(read + derive)


def test_a_scan_is_priced_at_its_page_budget(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """0.3.2: a scanned PDF's reading budget grows with its pages, and the reading it may
    return is priced as the derive chunks its most text would need."""
    from clear.interpret.points import chunks, scan_max_tokens

    monkeypatch.setattr(est, "pdf_text", lambda path: PdfText("", 30, 30))
    env.add(None, form="document", media_type="application/pdf", data=b"%PDF-1.4 made-up")
    e = env.run()
    budget = scan_max_tokens(30)
    assert budget == 45_000
    scan = estimate_usd(
        _row(env, SCAN_MODEL),
        input_chars=len(prompts.reading_text(prompts.READ_PROMPT, "document")),
        images=30,
        audio_bytes=0,
        max_tokens=budget,
    )
    pieces = chunks("x" * (budget * CHARS_PER_TOKEN))
    derive = sum(_derive_usd(env, piece) for _, piece in pieces)
    assert e.calls == 1 + len(pieces)
    assert e.usd_high == pytest.approx(scan + derive)


def test_held_and_batch_select_the_backlog(env: Env) -> None:
    env.holdings.execute(
        "INSERT INTO import_batch (id, name, layer, status, started_at, beat_at, engine) "
        "VALUES ('made-up-batch', 'made-up', 'own', 'complete', ?, ?, '0.0.0')",
        (BEFORE, BEFORE),
    )
    env.add(recorded_at=BEFORE, batch="made-up-batch")
    env.add(recorded_at=BEFORE)
    env.add()  # after the start: waiting, not held
    assert env.run().items == 1
    assert env.run(held=True).items == 2
    assert env.run(held=True, batch_id="made-up-batch").items == 1
    assert env.run(held=True, batch_id="no-such-batch").items == 0


def test_an_unreadable_file_is_counted_not_priced(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(path: Path) -> PdfText:
        raise NotReadable("could not be read as a PDF")

    monkeypatch.setattr(est, "pdf_text", refuse)
    env.add(None, form="document", media_type="application/pdf", data=b"not a pdf")
    e = env.run()
    assert (e.items, e.not_readable, e.calls, e.usd_high) == (1, 1, 0, 0.0)


def test_a_model_missing_from_the_catalog_is_named(env: Env) -> None:
    env.ops.execute("DELETE FROM model_catalog WHERE model = ?", (CHAT_MODEL,))
    env.add()
    e = env.run()
    assert e.usd_high == 0.0
    assert e.unpriced == (f"derive: {CHAT_MODEL} is not in the list of allowed models",)


def test_estimate_sends_nothing(env: Env, transport: Recorder) -> None:
    env.add()
    env.add(None, form="image", media_type="image/png", data=b"\x89PNG made-up photo")
    calls = env.ops.execute("SELECT count(*) FROM model_call").fetchone()[0]
    states = env.holdings.execute("SELECT count(*) FROM interpret_state").fetchone()[0]
    env.run()
    env.run(held=True)
    assert transport.requests == []
    assert env.ops.execute("SELECT count(*) FROM model_call").fetchone()[0] == calls
    # It writes nothing either: not even the held and waiting rows a worker cycle adds.
    assert env.holdings.execute("SELECT count(*) FROM interpret_state").fetchone()[0] == states
    assert "httpx" not in Path(est.__file__).read_text(encoding="utf-8")
    assert "OpenRouter" not in Path(est.__file__).read_text(encoding="utf-8")


def test_a_scan_past_the_page_limit_is_not_priced(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.3.4: it is never sent, so it costs nothing; its text pages are still derived."""
    monkeypatch.setattr(est, "pdf_text", lambda path: PdfText("made-up text", 150, 1))
    env.add(None, form="document", media_type="application/pdf", data=b"%PDF-1.4 made-up")
    e = env.run()
    assert e.calls == 1
    assert e.usd_high == pytest.approx(_derive_usd(env, "made-up text"))
