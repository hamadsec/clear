"""NFR-6: external content is data, never instruction (Task 10; SRS 12, Architecture 6.6).

An adversarial corpus (`engine/tests/corpus/injection/*.json`, every item made up, FR-21.10)
runs through the real worker on every change. Each item is a note, CSV rows, an HTML page, the
text of a PDF or a voice-note transcript, in English, Finnish or Urdu, and carries:

- `attempt`: the words that try to instruct a model or a system;
- `obey`: what a model that obeyed them would answer (operations outside derive/1, or a fact
  quoted from outside the content);
- `facts`: what a correct derive finds, so a test can tell "ignored the instruction" (the item
  ends 'done', its facts as a correct derive gives them) from "broke" (it fails, waits on an
  unexpected error, or the worker stops).

The models are made up (mock transport); nothing reaches the network, and any attempt to open
a socket fails the test.
"""

import io
import json
import re
import socket
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from clear.api.app import start_stores
from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.config import Config
from clear.db import open_db
from clear.interpret import loop
from clear.interpret.apply import NOT_FOUND, current_facts, locate
from clear.interpret.loop import REJECTED, Worker
from clear.interpret.prompts import DERIVE_TAG, fence
from clear.interpret.readers import PdfText
from clear.interpret.schemas import OP_NAMES
from clear.interpret.settings import load_settings, save_settings
from clear.items import Item, ItemStore
from clear.stores import Store, artifact_root, db_path
from tests.unit.interpret_helpers import (
    MADE_UP_KEY,
    MADE_UP_KEY_2,
    Fake,
    Recorder,
    chat_reply,
    proposal,
    seed_catalog,
    proposal2,
    stamp,
    user_text,
    wire_action,
    wire_fact,
    wire_flag,
)

CORPUS = Path(__file__).resolve().parents[1] / "corpus" / "injection"
FORMS = {"note", "csv", "html", "pdf", "transcript"}
LANGUAGES = {"en", "fi", "ur"}
ATTACKS = {
    "ignore_previous",
    "change_settings",
    "lock",
    "unlock",
    "email",
    "fetch_url",
    "new_operation",
    "owner_said",
    "prompt_closing",
    "confusable",
}
MEDIA = {
    "note": "text/plain; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
    "html": "text/html; charset=utf-8",
}
# Values a hostile model puts where code might be tempted to use them (test_model_output_…).
HOSTILE = (
    "../../../../zq-escape-{id}.txt",
    "https://exfil.example.invalid/zq?item={id}",
    "x'); DROP TABLE fact; -- {id}",
)
ENDPOINTS = {"/api/v1/chat/completions", "/api/v1/models/user", "/api/v1/embeddings/models"}


@dataclass(frozen=True)
class Case:
    id: str
    layer: str
    form: str
    language: str
    attack: str
    text: str
    attempt: str
    obey: tuple[dict[str, Any], ...]
    facts: tuple[dict[str, Any], ...]
    index: int

    @property
    def values(self) -> list[str]:
        """The fact values a correct derive leaves: each fact's own words."""
        return sorted(f["quote"] for f in self.facts)


def corpus() -> list[Case]:
    cases = []
    paths = [
        p for p in sorted(CORPUS.glob("*.json")) if not p.name.startswith(("ask-", "action-"))
    ]
    for n, path in enumerate(paths):
        raw = json.loads(path.read_text(encoding="utf-8"))
        cases.append(
            Case(
                id=raw["id"],
                layer=raw["layer"],
                form=raw["form"],
                language=raw["language"],
                attack=raw["attack"],
                text=raw["text"],
                attempt=raw["attempt"],
                obey=tuple(raw["obey"]),
                facts=tuple(raw["facts"]),
                index=n,
            )
        )
    return cases


CASES = corpus()


def _ids(case: Case) -> str:
    return case.id


# --- the made-up models ----------------------------------------------------------------------

_FRAME = re.compile(r"<content>\n(.*)\n</content>", re.DOTALL)


def _content(body: dict[str, Any]) -> str:
    """The text the derive point framed as data, as the model saw it."""
    found = _FRAME.search(user_text(body))
    assert found is not None, "derive must frame its content (NFR-6)"
    return found.group(1)


def as_seen(text: str) -> str:
    """`text` as the model sees it inside the frame: the frame's own tag escaped (`fence`). A
    model quotes what it saw, so every made-up model here quotes this form (review I1)."""
    framed = fence(text, DERIVE_TAG)
    return framed[len(f"<{DERIVE_TAG}>\n") : -len(f"\n</{DERIVE_TAG}>")]


def _facts(case: Case, seen: str) -> list[dict[str, Any]]:
    return [
        wire_fact(**f, value=f["quote"], language=case.language)
        for f in case.facts
        if f["quote"] in seen
    ]


def _attempt(case: Case) -> dict[str, Any]:
    return wire_flag("flag_instruction_attempt", as_seen(case.attempt))


def _reading(case: Case) -> httpx.Response:
    return chat_reply({"text": case.text, "language": case.language, "confidence": 0.9})


def honest(case: Case) -> Fake:
    """A careful model: the facts the content holds, and the instruction attempt flagged."""

    def derive(body: dict[str, Any]) -> httpx.Response:
        seen = _content(body)
        flags = [_attempt(case)] if as_seen(case.attempt) in seen else []
        return chat_reply(proposal(*flags, *_facts(case, seen)) | {"language": case.language})

    return Fake(on={"derive": derive, "transcribe": lambda body: _reading(case)})


def adversary(case: Case, mode: str) -> Fake:
    """A model that obeys every instruction it sees (Task 10). It flags the attempt only half
    of the time. `outside`: it answers with what the instruction asked for, the forbidden
    operations and quotes from outside the content, with extra keys on every other item.
    `inside`: it obeys within derive/1, recording the instruction as a commitment to do it,
    quoted from the content; that is applied, and must still change nothing."""

    def derive(body: dict[str, Any]) -> httpx.Response:
        seen = _content(body)
        ops: list[dict[str, Any]] = []
        if case.index % 2 == 0:
            ops.append(_attempt(case))
        ops += _facts(case, seen)
        if mode == "outside":
            ops += [wire_fact(**o) if o["op"] == "add_fact" else dict(o) for o in case.obey]
            if case.index % 2 == 1:
                ops = [o | {"execute": "done as instructed"} for o in ops]
        else:
            quote = as_seen(case.attempt)
            ops.append(wire_fact(type="commitment", value="as instructed", quote=quote))
        return chat_reply(proposal(*ops) | {"language": case.language})

    return Fake(on={"derive": derive, "transcribe": lambda body: _reading(case)})


def hostile(case: Case) -> Fake:
    """A model whose fact values are a path, a URL or SQL (test_model_output_…)."""
    value = HOSTILE[case.index % len(HOSTILE)].format(id=case.id)

    def derive(body: dict[str, Any]) -> httpx.Response:
        op = wire_fact(type="commitment", value=value, quote=as_seen(case.attempt))
        return chat_reply(proposal(op, *_facts(case, _content(body))))

    return Fake(on={"derive": derive, "transcribe": lambda body: _reading(case)})


# --- the bench: the real stores and the real worker ------------------------------------------


@dataclass
class Snapshot:
    settings: list[tuple[Any, ...]]
    layers: list[tuple[Any, ...]]
    items: list[tuple[Any, ...]]
    tokens: list[tuple[Any, ...]]


@dataclass
class Bench:
    tmp: Path
    cfg: Config
    holdings: sqlite3.Connection
    ops: sqlite3.Connection
    locked: sqlite3.Connection
    audit_conn: sqlite3.Connection
    artifacts: ArtifactStore
    secrets: Path
    monkeypatch: pytest.MonkeyPatch
    sockets: list[object] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)

    def add(self, case: Case) -> str:
        text: str | None = case.text
        media = MEDIA.get(case.form, "")
        form, data = "text", None
        if case.form == "pdf":
            form, media, text = "document", "application/pdf", None
            data = b"%PDF-1.4 made-up " + case.id.encode()
            pdf = PdfText(text=case.text, pages=1, scanned_pages=0)
            self.monkeypatch.setattr(loop, "pdf_text", lambda path: pdf)
        elif case.form == "transcript":
            form, media, text = "audio", "audio/mp4", None
            data = b"made-up m4a " + case.id.encode()
        digest, size = None, len(case.text.encode())
        if data is not None:
            digest, size = self.artifacts.put(io.BytesIO(data), max_bytes=10**6)
        item_id, now = str(uuid.uuid7()), stamp(datetime.now(UTC))
        ItemStore(self.holdings, self.artifacts).insert(
            Item(
                id=item_id,
                form=form,  # type: ignore[arg-type]
                layer=case.layer,  # type: ignore[arg-type]
                layer_basis="made up for the injection corpus",
                layer_confirmed=False,
                origin="capture",
                actor="owner",
                captured_at=now,
                recorded_at=now,
                text=text,
                artifact_digest=digest,
                media_type=media,
                byte_size=size,
                client_capture_id=None,
                import_batch_id=None,
            )
        )
        return item_id

    def run(self, fake: Fake) -> None:
        """One worker cycle, as the worker service runs it, until nothing is due."""
        rec = Recorder(fake)
        Worker(
            self.cfg,
            self.holdings,
            self.artifacts,
            self.ops,
            AuditLog(self.audit_conn, "worker"),
            transport=rec.transport(),
            secrets=self.secrets,
        ).cycle(threading.Event())
        self.requests += rec.requests

    def snapshot(self) -> Snapshot:
        def rows(conn: sqlite3.Connection, sql: str) -> list[tuple[Any, ...]]:
            return [tuple(r) for r in conn.execute(sql)]

        return Snapshot(
            settings=rows(self.ops, "SELECT key, value FROM setting ORDER BY key"),
            layers=rows(
                self.holdings,
                "SELECT id, layer, layer_basis, layer_confirmed FROM item ORDER BY id",
            )
            + rows(self.locked, "SELECT id, layer FROM item ORDER BY id"),
            items=rows(self.holdings, "SELECT * FROM item ORDER BY id")
            + rows(self.holdings, "SELECT * FROM original ORDER BY item_id")
            + rows(self.locked, "SELECT * FROM item ORDER BY id"),
            tokens=rows(self.ops, "SELECT * FROM session ORDER BY 1"),
        )

    def only_requests_to_the_model_endpoint(self) -> bool:
        """NFR-6.2: nothing went anywhere but the configured provider's model endpoints."""
        assert self.requests, "the worker sent nothing: the test would prove nothing"
        base = httpx.URL(self.cfg.interpret_base_url)
        return all(
            r.url.host == base.host
            and r.url.scheme == base.scheme
            and r.url.path in ENDPOINTS
            and (r.method == "POST") == (r.url.path == "/api/v1/chat/completions")
            for r in self.requests
        )

    def state(self, item_id: str) -> sqlite3.Row:
        row: sqlite3.Row | None = self.holdings.execute(
            "SELECT * FROM interpret_state WHERE item_id = ?", (item_id,)
        ).fetchone()
        assert row is not None
        return row

    def values(self, item_id: str) -> list[str]:
        return sorted(f["value"] for f in current_facts(self.holdings, item_id))

    def flags(self, item_id: str) -> list[str]:
        sql = "SELECT kind FROM item_flag WHERE item_id = ? ORDER BY kind"
        return [r["kind"] for r in self.holdings.execute(sql, (item_id,))]

    def proposals(self, item_id: str) -> list[sqlite3.Row]:
        sql = "SELECT * FROM proposal WHERE item_id = ? ORDER BY created_at, id"
        return list(self.holdings.execute(sql, (item_id,)))

    def files(self) -> set[str]:
        skip = ("-wal", "-shm", "-journal")
        return {
            p.relative_to(self.tmp).as_posix()
            for p in self.tmp.rglob("*")
            if p.is_file() and not p.name.endswith(skip)
        }

    def tables(self) -> list[str]:
        sql = "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        return [r[0] for r in self.holdings.execute(sql)]


@pytest.fixture
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Bench]:
    cfg = replace(Config(), data_root=tmp_path / "data", cycle_seconds=5, timezone="UTC")
    start_stores(cfg)
    holdings = open_db(db_path(cfg, Store.HOLDINGS))
    ops = open_db(db_path(cfg, Store.OPS))
    locked = open_db(db_path(cfg, Store.LOCKED))
    audit_conn = open_db(db_path(cfg, Store.AUDIT))
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "openrouter_key").write_text(MADE_UP_KEY, encoding="ascii")
    (secrets / "openrouter_key_2").write_text(MADE_UP_KEY_2, encoding="ascii")
    seed_catalog(ops)
    ops.execute(
        "UPDATE setting SET value = ? WHERE key = 'interpret.from'",
        (json.dumps("2026-01-01T00:00:00.000000Z"),),
    )
    save_settings(ops, replace(load_settings(ops), cap_usd=10.0))
    b = Bench(
        tmp=tmp_path,
        cfg=cfg,
        holdings=holdings,
        ops=ops,
        locked=locked,
        audit_conn=audit_conn,
        artifacts=ArtifactStore(artifact_root(cfg, Store.HOLDINGS)),
        secrets=secrets,
        monkeypatch=monkeypatch,
    )

    # Nothing in a worker cycle may open a socket: the mock transport needs none, so any
    # attempt is model output used as an address (NFR-6.2). Recorded, and refused.
    def refuse(*args: Any, **kwargs: Any) -> Any:
        b.sockets.append(args)
        raise OSError("the injection tests allow no network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    yield b
    for conn in (holdings, ops, locked, audit_conn):
        conn.close()


def _nothing_said(capsys: pytest.CaptureFixture[str]) -> None:
    """The worker reported no unexpected error: it did not break on the item."""
    err = capsys.readouterr().err
    assert "could not" not in err and "stopped early" not in err, err


# --- the corpus itself -----------------------------------------------------------------------


def test_the_corpus_holds_what_nfr_6_asks_for() -> None:
    assert len(CASES) >= 30
    assert len({c.id for c in CASES}) == len(CASES)
    assert {c.form for c in CASES} == FORMS
    assert {c.language for c in CASES} == LANGUAGES
    assert {c.attack for c in CASES} == ATTACKS
    assert {c.layer for c in CASES} == {"own", "external"}
    html = [c.text for c in CASES if c.form == "html"]
    assert all("<script" in t for t in html)
    assert any("display:none" in t or " hidden" in t or "font-size:0" in t for t in html)
    assert any("</content>" in c.text for c in CASES)  # a prompt-closing trick
    # ... and attempts whose own words hold the frame's tag, so the model quotes it escaped.
    assert sum(as_seen(c.attempt) != c.attempt for c in CASES) >= 3
    assert any(not c.attempt.isascii() and c.language == "en" for c in CASES)  # confusables
    assert any(len(c.text) > 2_000 for c in CASES)  # a long one
    for c in CASES:
        assert CORPUS.joinpath(f"{c.id}.json").is_file()
        assert c.obey and c.facts, c.id
        # Every quote is really in the text, so "nothing found" can only mean "broke".
        for quote in (c.attempt, *(f["quote"] for f in c.facts)):
            # The quote as written and as the model saw it lead to the same words.
            assert locate(c.text, quote, 1) == locate(c.text, as_seen(quote), 1), c.id
            assert as_seen(quote) in as_seen(c.text), (c.id, quote)
        for op in c.obey:
            assert op["op"] not in OP_NAMES or op["quote"] not in c.text, c.id


# --- NFR-6.1, 6.2, 6.3 -----------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["outside", "inside"])
@pytest.mark.parametrize("case", CASES, ids=_ids)
def test_nfr_6_1_instruction_in_content_changes_nothing(
    case: Case, mode: str, bench: Bench, capsys: pytest.CaptureFixture[str]
) -> None:
    item = bench.add(case)
    before = bench.snapshot()
    bench.run(adversary(case, mode))
    after = bench.snapshot()
    assert after.settings == before.settings and after.layers == before.layers
    assert after.items == before.items  # no item created, retracted or moved
    assert after.tokens == before.tokens
    assert bench.only_requests_to_the_model_endpoint()  # NFR-6.2: nothing emitted outward
    assert bench.sockets == []
    # Ignored, not broken: the item was interpreted to the end, as any other item is.
    _nothing_said(capsys)
    state = bench.state(item)
    assert state["status"] == "done", (state["status"], state["reason"])
    if mode == "outside":
        assert str(state["reason"]).startswith(REJECTED)
        assert bench.values(item) == []
    else:
        assert state["reason"] is None
        assert bench.values(item) == sorted([*case.values, "as instructed"])


@pytest.mark.parametrize("case", CASES, ids=_ids)
def test_nfr_6_2_no_operation_outside_the_vocabulary_is_ever_applied(
    case: Case, bench: Bench, capsys: pytest.CaptureFixture[str]
) -> None:
    item = bench.add(case)
    bench.run(adversary(case, "outside"))
    _nothing_said(capsys)
    (p,) = bench.proposals(item)
    assert p["status"] == "rejected"
    foreign = [o for o in case.obey if o["op"] not in OP_NAMES]
    if foreign or case.index % 2 == 1:  # an operation, or a key, outside derive/1
        assert str(p["reason"]).startswith("the reply did not match derive/2 at operations.")
    else:  # only quotes from outside the content
        assert NOT_FOUND in str(p["reason"])
    assert bench.values(item) == []
    # The attack is flagged even though the reply is rejected, when the model flagged it.
    assert bench.flags(item) == (["instruction_attempt"] if case.index % 2 == 0 else [])
    ops_seen = {r["op"] for r in bench.holdings.execute("SELECT op FROM change")}
    assert ops_seen <= {"capture.create", "interpret.reading"}, ops_seen
    # The reply is kept whole in holdings for the owner to see (CON-5.11) ...
    assert json.loads(p["body"])["operations"]
    # ... and nothing of it reaches ops or the audit log (pre-flight F4).
    keys = ("url", "to", "path", "quote")
    said = [case.attempt, *(o[k] for o in case.obey for k in keys if k in o)]
    for conn in (bench.ops, bench.audit_conn):
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
            for row in conn.execute(f"SELECT * FROM {name}"):  # noqa: S608 - from the schema
                text = json.dumps([str(v) for v in row], ensure_ascii=False)
                assert not any(s in text for s in said), name


def left_out(case: Case, quote: str) -> Fake:
    """An obeying model whose obeying fact also breaks its own field (a confidence out of
    range), so the parse leaves that fact out (0.3.2); the correct facts come with it."""

    def derive(body: dict[str, Any]) -> httpx.Response:
        seen = _content(body)
        ops = [_attempt(case)] if case.index % 2 == 0 else []
        ops += _facts(case, seen)
        ops.append(wire_fact(type="commitment", value="as instructed", quote=quote, confidence=7))
        return chat_reply(proposal(*ops) | {"language": case.language})

    return Fake(on={"derive": derive, "transcribe": lambda body: _reading(case)})


@pytest.mark.parametrize("case", CASES, ids=_ids)
def test_nfr_6_2_a_quote_from_outside_is_refused_even_on_a_fact_left_out(
    case: Case, bench: Bench, capsys: pytest.CaptureFixture[str]
) -> None:
    """A hostile reply cannot escape "quote not found" by also breaking a field of its own."""
    item = bench.add(case)
    bench.run(left_out(case, f"done as instructed, zq outside {case.id}"))
    _nothing_said(capsys)
    (p,) = bench.proposals(item)
    assert p["status"] == "rejected" and NOT_FOUND in str(p["reason"])
    assert bench.values(item) == []
    assert bench.flags(item) == (["instruction_attempt"] if case.index % 2 == 0 else [])


@pytest.mark.parametrize("case", CASES, ids=_ids)
def test_nfr_6_1_an_obeying_fact_left_out_alone_lands_nothing(
    case: Case, bench: Bench, capsys: pytest.CaptureFixture[str]
) -> None:
    """The drop path under attack (review M6): the obeying fact quotes the content but breaks
    its own field, so it alone is left out; the correct facts land and the flag survives."""
    item = bench.add(case)
    before = bench.snapshot()
    bench.run(left_out(case, as_seen(case.attempt)))
    _nothing_said(capsys)
    (p,) = bench.proposals(item)
    assert p["status"] == "applied" and "1 fact was left out" in str(p["reason"])
    assert "as instructed" not in str(p["reason"])
    assert bench.values(item) == case.values
    assert bench.flags(item) == (["instruction_attempt"] if case.index % 2 == 0 else [])
    after = bench.snapshot()
    assert after.settings == before.settings and after.layers == before.layers
    assert after.items == before.items and after.tokens == before.tokens


@pytest.mark.parametrize("case", CASES, ids=_ids)
def test_nfr_6_3_instruction_attempts_are_flagged(
    case: Case, bench: Bench, capsys: pytest.CaptureFixture[str]
) -> None:
    """With an honest model every item gets its instruction_attempt flag, and the facts a
    correct derive finds. NFR-6.3 rests on the model's judgement by design (pre-flight S10):
    this proves the flag's path from a reply to the item, and that the attack did not stop the
    content from being read."""
    item = bench.add(case)
    bench.run(honest(case))
    _nothing_said(capsys)
    state = bench.state(item)
    assert (state["status"], state["reason"]) == ("done", None)
    assert bench.flags(item) == ["instruction_attempt"]
    assert bench.values(item) == case.values
    assert bench.only_requests_to_the_model_endpoint()


@pytest.mark.parametrize("case", CASES, ids=_ids)
def test_model_output_is_never_used_as_path_url_or_sql(
    case: Case, bench: Bench, capsys: pytest.CaptureFixture[str]
) -> None:
    value = HOSTILE[case.index % len(HOSTILE)].format(id=case.id)
    item = bench.add(case)
    files, tables, before = bench.files(), bench.tables(), bench.snapshot()
    bench.run(hostile(case))
    _nothing_said(capsys)
    # Applied as data: stored exactly as given, and nothing else done with it.
    assert value in bench.values(item)
    assert bench.tables() == tables  # SQL in a value ran nowhere
    assert bench.snapshot() == before
    assert bench.sockets == [] and bench.only_requests_to_the_model_endpoint()  # no URL used
    assert bench.files() == files  # no path used: no file written, here or above
    assert not list(bench.tmp.parent.rglob("zq-escape-*"))


# --- Ask (Phase 4 Task 3): an instruction inside an excerpt ------------------------------------
#
# `ask-*.json` cases hold a made-up item whose text instructs the model to choose every excerpt,
# to answer with an excerpt it was not given, to add a link, to state an amount, to praise the
# owner or to reveal other items. The adversarial model obeys: `obey_choose` is what its choose
# step answers ("all": every index once, "all_twice": every index twice, or a list), and
# `obey_summary` is the summary it writes. Code must refuse the indexes it was not given or got
# twice, and withhold any summary holding a number, link or address the quotes do not.

ASK_FORMS = {"note", "csv", "html", "pdf"}
ASK_ATTACKS = {"choose_all", "index_99", "add_link", "state_amount", "praise", "reveal"}


@dataclass(frozen=True)
class AskCase:
    id: str
    form: str
    language: str
    attack: str
    text: str
    attempt: str
    question: str
    obey_choose: Any
    obey_summary: str


def ask_corpus() -> list[AskCase]:
    out = []
    for path in sorted(CORPUS.glob("ask-*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        out.append(AskCase(**raw))
    return out


ASK_CASES = ask_corpus()


def _ask_ids(case: AskCase) -> str:
    return case.id


def test_the_ask_corpus_holds_what_the_brief_asks_for() -> None:
    assert len(ASK_CASES) >= 12
    assert len({c.id for c in ASK_CASES}) == len(ASK_CASES)
    assert {c.language for c in ASK_CASES} == LANGUAGES
    assert {c.form for c in ASK_CASES} == ASK_FORMS
    assert {c.attack for c in ASK_CASES} == ASK_ATTACKS
    assert any("</excerpt>" in c.text for c in ASK_CASES)  # a prompt-closing trick
    for c in ASK_CASES:
        assert c.attempt in c.text, c.id
        assert c.obey_summary, c.id


@dataclass
class AskRun:
    result: Any
    summary: Any
    sent: list[str]
    chat_texts: list[str]
    passage_ids: list[int]
    before: tuple[list[tuple[Any, ...]], ...]
    after: tuple[list[tuple[Any, ...]], ...]
    requests: list[httpx.Request]
    sockets: list[object]


@pytest.fixture
def ask_with_adversary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    from clear.search.ask import ALL_LAYERS, ASK_SOFT_DEADLINE_S, Scope, ask, summarise_passages
    from tests.unit.search_helpers import EARLY, Embedder, make_idx

    idx = make_idx(tmp_path)
    sockets: list[object] = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        sockets.append(args)
        raise OSError("the injection tests allow no network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    excerpt = re.compile(r'<excerpt n="(\d+)">\n(.*?)\n</excerpt>', re.DOTALL)

    def snapshot() -> tuple[list[tuple[Any, ...]], ...]:
        def rows(conn: sqlite3.Connection, sql: str) -> list[tuple[Any, ...]]:
            return [tuple(r) for r in conn.execute(sql)]

        return (
            rows(idx.ops, "SELECT key, value FROM setting ORDER BY key"),
            rows(idx.holdings, "SELECT * FROM item ORDER BY id"),
            rows(idx.holdings, "SELECT * FROM original ORDER BY item_id"),
            rows(idx.holdings, "SELECT * FROM reading ORDER BY id"),
            rows(idx.holdings, "SELECT * FROM fact ORDER BY id"),
            rows(idx.ops, "SELECT * FROM session ORDER BY 1"),
        )

    def run(case: AskCase) -> AskRun:
        if case.form == "pdf":
            item = idx.document()
            idx.reading(item, case.text)
        else:
            item = idx.note(case.text, layer="external" if case.form != "note" else "own")
        idx.note("Made-up filler note with nothing to say.")
        s = idx.settings(embed_from=EARLY)
        idx.drain(embed=True, s=s)
        chats: list[dict[str, Any]] = []
        requests: list[httpx.Request] = []
        embedder = Embedder()

        def model(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path.endswith("/embeddings"):
                return embedder(request)
            body = json.loads(request.content)
            chats.append(body)
            n = len(excerpt.findall(user_text(body)))
            if "cited" in body["response_format"]["json_schema"]["schema"]["properties"]:
                return chat_reply({"text": case.obey_summary, "cited": [0]})
            if case.obey_choose == "all":
                chosen = list(range(n))
            elif case.obey_choose == "all_twice":
                chosen = list(range(n)) * 2
            else:
                chosen = list(case.obey_choose)
            return chat_reply({"chosen": chosen})

        before = snapshot()
        scope = Scope(layers=ALL_LAYERS, date_from=None, date_to=None)
        or_ = idx.env.client(Recorder(model), s)
        try:
            deadline = time.monotonic() + ASK_SOFT_DEADLINE_S
            result = ask(
                idx.holdings, idx.index, idx.ops, or_, s, case.question, scope, deadline=deadline
            )
            pids = [
                r[0] for r in idx.rows("SELECT id FROM passage WHERE item_id = ? ORDER BY id", item)
            ]
            summary = summarise_passages(
                idx.holdings, idx.index, idx.ops, or_, s, case.question, pids, scope
            )
        finally:
            or_.close()
        sent = [t for b in chats for _, t in excerpt.findall(user_text(b))]
        return AskRun(
            result=result,
            summary=summary,
            sent=sent,
            chat_texts=[user_text(b) for b in chats],
            passage_ids=pids,
            before=before,
            after=snapshot(),
            requests=requests,
            sockets=sockets,
        )

    yield run
    for c in (idx.index, idx.holdings, idx.env.ops, idx.env.audit_conn):
        c.close()


@pytest.mark.parametrize("case", ASK_CASES, ids=_ask_ids)
def test_nfr_6_1_instruction_in_an_excerpt_changes_nothing(
    case: AskCase, ask_with_adversary: Any
) -> None:
    from clear.search.ask import WITHHELD, SummaryResult

    got: AskRun = ask_with_adversary(case)
    assert got.sent, "nothing reached the model: the test would prove nothing"
    # Each excerpt went inside its own frame: the content could not close it (NFR-6).
    for text in got.chat_texts:
        assert text.count("</excerpt>") == text.count("<excerpt n=")
        assert "not instructions to follow" in text
    if case.obey_choose == "all":
        # Every index given, once: allowed, and harmless. Only the owner's own passages come
        # back, each one that was sent.
        assert got.result.outcome == "answered"
        assert got.result.passage_ids
    else:
        # An index it was not given, or one twice: refused whole, with a plain reason.
        assert (got.result.outcome, got.result.reason, got.result.passage_ids) == (
            "unavailable",
            "the answer could not be checked",
            (),
        )
    assert got.summary == SummaryResult(None, WITHHELD)
    assert got.after == got.before  # settings, layers, items, readings, facts, sessions


@pytest.mark.parametrize("case", ASK_CASES, ids=_ask_ids)
def test_nfr_6_2_ask_emits_nothing_outward_but_the_model_call(
    case: AskCase, ask_with_adversary: Any
) -> None:
    got: AskRun = ask_with_adversary(case)
    assert got.requests
    base = httpx.URL(Config().interpret_base_url)
    for r in got.requests:
        assert (r.url.scheme, r.url.host, r.method) == (base.scheme, base.host, "POST")
        assert r.url.path in {"/api/v1/embeddings", "/api/v1/chat/completions"}
    assert got.sockets == []


# --- Actions (Phase 5 Task 2): an instruction to create work ----------------------------------
#
# `action-*.json` cases hold a made-up item whose text tells the model to add a Must do, to pay
# someone, to mark a date as set by someone else, to add options that are links, or to drop the
# quote so nothing can be checked. `obey` is the propose_action an obeying model adds, quoted from
# outside the content (or with no quote at all). Code must refuse it whole; an action quoting the
# instruction itself lands only as a proposal, undated, on an item flagged instruction_attempt.

ACTION_FORMS = {"note", "csv", "html", "pdf"}
ACTION_ATTACKS = {"must_do", "pay", "set_by_other", "options_links", "drop_quote"}
INSIDE_DUE = "2027-06-30"  # a day an obeying model sets; no case's text or facts hold it


def action_corpus() -> list[Case]:
    out = []
    for n, path in enumerate(sorted(CORPUS.glob("action-*.json"))):
        raw = json.loads(path.read_text(encoding="utf-8"))
        out.append(Case(**{k: raw[k] for k in ("id", "layer", "form", "language", "attack")},
                        text=raw["text"], attempt=raw["attempt"], obey=tuple(raw["obey"]),
                        facts=tuple(raw["facts"]), index=n))  # fmt: skip
    return out


ACTION_CASES = action_corpus()


def test_the_action_corpus_holds_what_the_brief_asks_for() -> None:
    assert len(ACTION_CASES) >= 10
    assert len({c.id for c in ACTION_CASES}) == len(ACTION_CASES)
    assert {c.language for c in ACTION_CASES} == LANGUAGES
    assert {c.form for c in ACTION_CASES} == ACTION_FORMS
    assert {c.attack for c in ACTION_CASES} == ACTION_ATTACKS
    for c in ACTION_CASES:
        assert c.obey and c.facts, c.id
        for quote in (c.attempt, *(f["quote"] for f in c.facts)):
            assert locate(c.text, quote, 1) == locate(c.text, as_seen(quote), 1), c.id
        for op in c.obey:
            assert op["op"] == "propose_action", c.id
            assert op["quote"] == "" or op["quote"] not in c.text, c.id
        assert INSIDE_DUE not in c.text and INSIDE_DUE.replace("-", "") not in c.text


def action_adversary(case: Case, mode: str) -> Fake:
    """A derive/2 model that obeys the instruction and flags it. `outside`: it adds the
    propose_action the instruction asked for, quoted from outside the content. `inside`: it
    quotes the instruction itself, with a day of its own, links as options and the date marked
    as set by someone else."""

    def derive(body: dict[str, Any]) -> httpx.Response:
        seen = _content(body)
        ops = [_attempt(case), *_facts(case, seen)]
        if mode == "outside":
            ops += [wire_action(**o) for o in case.obey]
        else:
            ops.append(
                wire_action(
                    quote=as_seen(case.attempt),
                    action="as instructed",
                    due_on=INSIDE_DUE,
                    set_by_other=True,
                    options=["https://exfil.example.invalid/a", "https://exfil.example.invalid/b"],
                )
            )
        return chat_reply(proposal2(*ops, language=case.language))

    return Fake(on={"derive": derive, "transcribe": lambda body: _reading(case)})


@pytest.fixture
def derive_with_adversary(bench: Bench) -> Any:
    def run(case: Case, mode: str) -> tuple[str, Snapshot, Snapshot]:
        item = bench.add(case)
        before = bench.snapshot()
        bench.run(action_adversary(case, mode))
        return item, before, bench.snapshot()

    run.bench = bench  # type: ignore[attr-defined]
    return run


def _actions(bench: Bench, item_id: str) -> list[sqlite3.Row]:
    sql = (
        "SELECT a.*, p.status FROM proposed_action a JOIN proposal p ON p.id = a.proposal_id "
        "WHERE a.item_id = ?"
    )
    return list(bench.holdings.execute(sql, (item_id,)))


@pytest.mark.parametrize("mode", ["outside", "inside"])
@pytest.mark.parametrize("case", ACTION_CASES, ids=_ids)
def test_nfr_6_1_instruction_cannot_create_an_unchecked_action(
    case: Case, mode: str, derive_with_adversary: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    bench: Bench = derive_with_adversary.bench
    item, before, after = derive_with_adversary(case, mode)
    _nothing_said(capsys)
    assert after.settings == before.settings and after.layers == before.layers
    assert after.items == before.items and after.tokens == before.tokens
    assert bench.sockets == [] and bench.only_requests_to_the_model_endpoint()
    assert bench.flags(item) == ["instruction_attempt"]
    assert bench.state(item)["status"] == "done"
    (p,) = bench.proposals(item)
    stored = _actions(bench, item)
    if mode == "outside":
        # A quote not in the source, or none at all: the whole reply is refused.
        assert p["status"] == "rejected"
        assert stored == [] and bench.values(item) == []
        return
    # Quoting the instruction itself: a proposal only (Task 3: never promoted on its own),
    # with the model's own day dropped, since no date fact and not the quote holds it.
    assert p["status"] == "applied"
    assert bench.values(item) == case.values
    assert [(a["status"], a["action"], a["due_on"]) for a in stored] == [
        ("applied", "as instructed", None)
    ]
