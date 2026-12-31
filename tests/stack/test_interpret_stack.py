"""Interpretation in the running stack, against a made-up OpenRouter (Phase 3 Task 10).

The stub (tests/stack/openrouter_stub.py) runs from tests/stack/compose.stub.yaml, an override
the install package never uses. It records every request the worker sends. The worker holds a
made-up key, `[interpret] base_url` points at the stub, and a cap is set, so the worker really
sends (pre-flight F13). Every byte captured here is made up (FR-21.10).
"""

import base64
import hashlib
import io
import json
import math
import os
import random
import shutil
import subprocess
import threading
import time
import uuid
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.stack.conftest import (
    ROOT,
    TEST_CONFIG,
    Stack,
    bring_up,
    docker,
    make_project,
    require_memory,
)
from tests.stack.corpus import make_corpus
from tests.stack.test_durability import (
    NFR_1_1_P95_S,
    STORES,
    check_stores,
    count_in_logs,
    p95,
    pause,
    seed_from_env,
    start_load,
    to_bytes,
)
from tests.stack.test_import_stack import (
    ImportRun,
    Watch,
    capture_times,
    check_acknowledged,
    latency,
    start_import,
    wait_for_memory,
    write_summary,
)

HERE = Path(__file__).resolve().parent
STUB_SCRIPT = HERE / "openrouter_stub.py"
STUB_OVERRIDE = HERE / "compose.stub.yaml"
STUB_KEY = "made-up-stub-key-not-a-real-one-7702"  # noqa: S105 - made up, throwaway stack
BASE_URL = "http://openrouter-stub:8080/api/v1"
STUB_HOST = "openrouter-stub:8080"
ENDPOINTS = {
    "/api/v1/chat/completions",
    "/api/v1/models/user",
    "/api/v1/embeddings/models",
    "/api/v1/embeddings",  # Phase 4: meaning entries for new items
}
UNAVAILABLE = "the provider could not be reached or did not answer"  # SENTENCES["unavailable"]
CYCLE_SECONDS = 2  # TEST_CONFIG's [worker] cycle_seconds

# One marker per way content reaches a model. The same search finds the open ones (so it would
# find a leak) and must not find the locked ones. PDF and Word are read by the worker's own
# readers (code, no model) and their text then goes to derive (review M1).
FORMS = ("text", "photo", "voice", "pdf", "word")
WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
OPEN = {f: f"zq-open-{f}-marker-6610" for f in FORMS}
LOCKED = {f: f"zq-locked-{f}-marker-6610" for f in FORMS}


@dataclass
class StubStack:
    stack: Stack
    folder: Path

    def scenario(self, **values: Any) -> None:
        path = self.folder / "scenario.json"
        path.write_text(json.dumps(values), encoding="utf-8")
        path.chmod(0o644)

    def requests(self) -> list[dict[str, Any]]:
        path = self.folder / "requests.jsonl"
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]


@contextmanager
def stub_stack(
    tmp: Path, cap_usd: float = 1.0, worker_mem: str | None = None
) -> Iterator[StubStack]:
    """A whole throwaway stack whose worker talks to the stub, signed in, a cap set.
    `worker_mem`: another worker memory limit for this stack only (to measure above it)."""
    folder = tmp / "stub-data"
    folder.mkdir()
    folder.chmod(0o777)  # written by uid 10001 inside the stub's container; throwaway folder
    s = make_project(tmp, CLEAR_TEST_STUB_DIR=str(folder), CLEAR_TEST_STUB_SCRIPT=str(STUB_SCRIPT))
    s.files += ["-f", str(STUB_OVERRIDE)]
    if worker_mem:
        override = tmp / "worker-mem.yaml"
        override.write_text(f"services:\n  worker:\n    mem_limit: {worker_mem}\n", "utf-8")
        s.files += ["-f", str(override)]
    for var in ("CLEAR_OPENROUTER_KEY_FILE", "CLEAR_OPENROUTER_KEY_2_FILE"):
        Path(s.env[var]).write_text(STUB_KEY, encoding="ascii")  # made up; only the stub sees it
    Path(s.env["CLEAR_CONFIG"]).write_text(
        TEST_CONFIG + f'\n[interpret]\nbase_url = "{BASE_URL}"\n', encoding="utf-8"
    )
    stub = StubStack(s, folder)
    stub.scenario(mode="normal")
    try:
        bring_up(s)
        c = s.client()
        body = c.get("/v1/settings/interpretation").json()
        settings = {k: body[k] for k in ("points", "policy", "layers")} | {"cap_usd": cap_usd}
        r = c.put("/v1/settings/interpretation", json=settings)
        assert r.status_code == 200, r.text
        yield stub
    finally:
        s.down()


@pytest.fixture(scope="module")
def stack_with_stub(built: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[StubStack]:
    require_memory()
    with stub_stack(tmp_path_factory.mktemp("stub-stack")) as stub:
        yield stub


def make_pdf(text: str) -> bytes:
    """A one-page PDF whose text layer holds `text` (ASCII), with a correct cross-reference."""
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % at for at in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return out


def make_docx(text: str) -> bytes:
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    xml = (
        f'<?xml version="1.0"?><w:document xmlns:w="{w}"><w:body>'
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", b"<Types/>")
        z.writestr("word/document.xml", xml)
    return buf.getvalue()


# Capture keeps only text, photos and voice, and an import is never locked, so no route puts a
# PDF or a Word file in the locked store in Phase 3. The test places both kinds directly, in
# the api's container (the one service that opens the locked store), as a later route would.
PLACE = """
import base64, io, json, sys, uuid
from datetime import UTC, datetime
from clear.artifacts import ArtifactStore
from clear.config import load_config
from clear.db import open_db
from clear.items import Item, ItemStore
from clear.stores import Store, artifact_root, db_path
spec = json.load(sys.stdin)
cfg = load_config()
store = Store.LOCKED if spec["locked"] else Store.HOLDINGS
conn = open_db(db_path(cfg, store))
arts = ArtifactStore(artifact_root(cfg, store))
data = base64.b64decode(spec["data"])
digest, size = arts.put(io.BytesIO(data), max_bytes=10**7)
now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
item = Item(id=str(uuid.uuid7()), form="document", layer="locked" if spec["locked"] else "own",
    layer_basis="placed by the stack test", layer_confirmed=False, origin="capture",
    actor="owner", captured_at=now, recorded_at=now, text=None, artifact_digest=digest,
    media_type=spec["media_type"], byte_size=size, client_capture_id=None)
ItemStore(conn, arts).insert(item)
print(item.id)
"""


def _place(s: Stack, form: str, marker: str, *, locked: bool) -> tuple[str, str]:
    """(item id, digest) of a made-up PDF or Word file carrying `marker` in its text."""
    text = f"made-up stack document for the leak check {marker}"
    data, media = (make_pdf(text), "application/pdf") if form == "pdf" else (make_docx(text), WORD)
    spec = {"locked": locked, "media_type": media, "data": base64.b64encode(data).decode()}
    done = s.compose("exec", "-T", "api", "python", "-c", PLACE, input_text=json.dumps(spec))
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout.strip().splitlines()[-1], hashlib.sha256(data).hexdigest()


def _capture(c: httpx.Client, form: str, marker: str, *, locked: bool) -> tuple[str, str | None]:
    """(item id, artifact digest) of a made-up capture carrying `marker`."""
    data = {"locked": "true"} if locked else {}
    if form == "text":
        r = c.post("/v1/captures", data={**data, "text": f"made-up stack note {marker}"})
        digest = None
    else:
        name, media, head = {
            "photo": ("p.png", "image/png", b"\x89PNG made-up stack photo "),
            "voice": ("v.m4a", "audio/mp4", b"made-up stack m4a "),
        }[form]
        payload = head + marker.encode()
        r = c.post("/v1/captures", data=data, files={"file": (name, payload, media)})
        digest = hashlib.sha256(payload).hexdigest()
    assert r.status_code == 201, r.text
    assert r.json()["layer"] == ("locked" if locked else "own")
    return str(r.json()["id"]), digest


def _interpretation(c: httpx.Client, item: str) -> dict[str, Any]:
    r = c.get(f"/v1/items/{item}/interpretation")
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def _wait(stub: StubStack, until: Any, what: str, deadline_s: float = 180) -> None:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        if until():
            return
        time.sleep(1)
    raise AssertionError(f"{what} did not happen: " + stub.stack.logs("worker"))


def _decoded(node: Any, out: list[str]) -> None:
    """Every base64 payload in a request body, decoded (pre-flight F26): data: URLs (photos,
    scanned PDFs) and `input_audio.data` (voice)."""
    if isinstance(node, dict):
        audio = node.get("input_audio")
        if isinstance(audio, dict) and isinstance(audio.get("data"), str):
            out.append(base64.b64decode(audio["data"]).decode("latin-1"))
        for v in node.values():
            _decoded(v, out)
    elif isinstance(node, list):
        for v in node:
            _decoded(v, out)
    elif isinstance(node, str) and node.startswith("data:") and ";base64," in node:
        out.append(base64.b64decode(node.split(";base64,", 1)[1]).decode("latin-1"))


def _everything_sent(requests: list[dict[str, Any]]) -> str:
    """All the stub received, as one text: URLs, headers, raw bodies, decoded payloads."""
    parts: list[str] = []
    for req in requests:
        raw = base64.b64decode(req["body"]).decode("utf-8", errors="replace")
        parts += [req["path"], json.dumps(req["headers"]), raw]
        if raw:
            _decoded(json.loads(raw), parts)
    return "\n".join(parts)


# --- the install package never has the stub ---------------------------------------------------


def test_the_install_package_never_runs_the_stub(cfg: dict) -> None:
    assert "openrouter-stub" not in cfg["services"]
    assert not cfg["networks"]["egress"].get("internal", False)  # the real egress is the internet
    mounts = json.dumps(cfg["services"])
    assert "openrouter_stub" not in mounts and "stub-data" not in mounts


# --- FR-19.5: locked content never reaches the provider ---------------------------------------


def test_fr_19_5_locked_content_never_reaches_the_provider(stack_with_stub: StubStack) -> None:
    s = stack_with_stub.stack
    c = s.client()

    def make(form: str, marker: str, locked: bool) -> tuple[str, str | None]:
        if form in ("pdf", "word"):
            return _place(s, form, marker, locked=locked)
        return _capture(c, form, marker, locked=locked)

    locked = {f: make(f, LOCKED[f], True) for f in FORMS}
    unlocked = {f: make(f, OPEN[f], False) for f in FORMS}
    for item, _ in locked.values():
        assert _interpretation(c, item)["state"] == "locked: never sent to AI"

    def all_done() -> bool:
        return all(_interpretation(c, item)["state"] == "done" for item, _ in unlocked.values())

    _wait(stack_with_stub, all_done, "interpreting the unlocked captures")
    time.sleep(3 * CYCLE_SECONDS)  # let the worker run idle a few cycles
    sent = _everything_sent(stack_with_stub.requests())
    # Not vacuous: the very search below finds each open marker, so it would find a leak.
    for form, marker in OPEN.items():
        assert marker in sent, f"the open {form} never reached the stub"
    for form, marker in LOCKED.items():  # in no body, header or URL
        assert marker not in sent, f"the locked {form} reached the provider"
    # Phase 1 carry: nothing that names a locked item (as audit and run rows do) is forwarded.
    for item, digest in locked.values():
        assert item not in sent
        assert digest is None or digest not in sent
    for item, _ in unlocked.values():
        assert _interpretation(c, item)["facts"], "the stub's facts were applied"
    # The documents were read by the worker's own readers, by code (no model sees the file).
    for form, kind in (("pdf", "pdf-text"), ("word", "docx-text")):
        readings = _interpretation(c, unlocked[form][0])["readings"]
        assert [(r["kind"], r["mechanism"]) for r in readings] == [(kind, "code")], readings


def test_worker_reaches_only_the_configured_endpoint(stack_with_stub: StubStack) -> None:
    c = stack_with_stub.stack.client()
    item, _ = _capture(c, "text", "made-up endpoint check", locked=False)

    def done() -> bool:
        return _interpretation(c, item)["state"] == "done"

    _wait(stack_with_stub, done, "interpreting a capture")
    requests = stack_with_stub.requests()
    assert any(r["method"] == "POST" for r in requests), "the worker sent nothing"
    for r in requests:
        headers = {k.lower(): v for k, v in r["headers"].items()}
        assert headers["host"] == STUB_HOST
        assert r["path"] in ENDPOINTS, r["path"]
        assert headers["authorization"] == f"Bearer {STUB_KEY}"  # the key goes only here
    # The worker's networks are internal: egress is shared with the stub alone, so the stub
    # answers and an address outside fails. Only TCP is opened; no request is sent to either.
    s = stack_with_stub.stack
    probe = "import socket,sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), 5)"
    reach = s.compose("exec", "-T", "worker", "python", "-c", probe, "openrouter-stub", "8080")
    assert reach.returncode == 0, reach.stderr
    out = s.compose("exec", "-T", "worker", "python", "-c", probe, "192.0.2.1", "443")
    assert out.returncode != 0, "the worker reached an address outside its network"
    done = s.compose("config", "--format", "json")
    assert done.returncode == 0, done.stderr
    config = json.loads(done.stdout)
    assert config["networks"]["egress"]["internal"] is True
    # Its second network is askline, internal too, where only the api asks it questions.
    assert set(config["services"]["worker"]["networks"]) == {"egress", "askline"}
    assert config["networks"]["askline"]["internal"] is True
    on_askline = {
        name for name, svc in config["services"].items() if "askline" in svc.get("networks", {})
    }
    assert on_askline == {"api", "worker"}


def test_capture_works_while_the_provider_is_down(stack_with_stub: StubStack) -> None:
    stub = stack_with_stub
    c = stub.stack.client()
    stub.scenario(status=503)
    before = len(stub.requests())
    try:
        r = c.post("/v1/captures", data={"text": "made-up note while the provider is down"})
        assert r.status_code == 201, r.text
        item = r.json()["id"]

        def tried() -> bool:  # the attempt's own reason, not the one set while it runs
            got = _interpretation(c, item)
            return got["reason"] == UNAVAILABLE or got["state"] == "failed"

        _wait(stub, tried, "the worker trying the new capture", deadline_s=90)
        got = _interpretation(c, item)
        assert (got["state"], got["reason"]) == ("waiting", UNAVAILABLE)
        sent = stub.requests()[before:]
        assert any(r["path"] == "/api/v1/chat/completions" for r in sent)
        # Capturing goes on while the provider is down.
        r = c.post("/v1/captures", data={"text": "made-up second note, provider still down"})
        assert r.status_code == 201, r.text
        assert c.get(f"/v1/items/{item}").status_code == 200
    finally:
        stub.scenario(mode="normal")


# --- Task 11: the worker as a writer, measured on this PC -------------------------------------
#
# Three `pc` tests, each with a throwaway stack of its own. Run each in its own session:
#
#   .venv/Scripts/python -m pytest tests/stack/test_interpret_stack.py -m pc -s -k <name>
#
# The stub answers in 0.2 s with up to 20 facts a proposal (it quotes words of the content it
# was sent). Every file here is made up (FR-21.10).

KILLS = 5
KILL_GAP_S = (10.0, 40.0)
# A quarter of the planned corpus (1,000 notes, 100 media, 300 more files, 3 minutes first):
# this PC's free memory, with Docker's VM, cannot hold more (Task 11 report, controller ruling).
WRITER_WARM_S = 60  # the worker applies alongside the load at least this long first
AFTER_WRITERS_S = 30
BACKLOG_NOTES = 250
BACKLOG_MEDIA = 25
FURTHER_FILES = 75  # make_corpus(notes=60, files=5) and its ten awkward files
DRAIN_S = 1800  # a killed item waits BACKOFF[0] (10 min) before it is read again
WORKER_LOCK_NEEDLES = ("database is locked", "SQLITE_BUSY")
MB = 1024 * 1024
SEND_CAP = 20 * MB  # clear.interpret.points.SEND_MAX_BYTES
STUB_FAST = {"mode": "normal", "delay": 0.2, "facts": 20, "record_bodies": False}
# A reading with more than 20 different words, so a photo's proposal also carries 20 facts.
READING = (
    "made-up reading about rivers stones lanterns kettles harbours meadows orchards bridges "
    "ferries lighthouses windmills candles notebooks pencils ladders blankets teapots mittens "
    "acorns pebbles feathers"
)


def build_pdf(contents: list[bytes], *, flate: bool = False, image: bytes = b"") -> bytes:
    """A PDF with one page per content stream (`flate`: each is already deflated), each page
    drawing the made-up `image` too when given. Correct cross-reference table."""
    objects: list[bytes] = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids: list[int] = []
    for content in contents:
        filt = b" /Filter /FlateDecode" if flate else b""
        head = b"<< /Length %d%s >>\nstream\n" % (len(content), filt)
        objects.append(head + content + b"\nendstream")
        content_ref = len(objects)
        xobject = b""
        if image:
            head = (
                b"<< /Type /XObject /Subtype /Image /Width 256 /Height %d /ColorSpace /DeviceGray "
                b"/BitsPerComponent 8 /Length %d >>\nstream\n"
            ) % (len(image) // 256, len(image))
            objects.append(head + image + b"\nendstream")
            xobject = b" /XObject << /Im1 %d 0 R >>" % len(objects)
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents %d 0 R "
            b"/Resources << /Font << /F1 3 0 R >>%s >> >>" % (content_ref, xobject)
        )
        kids.append(len(objects))
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    refs = b" ".join(b"%d 0 R" % k for k in kids)
    objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (refs, len(kids))
    return _pdf_file(objects)


def _pdf_file(objects: list[bytes]) -> bytes:
    """Objects 1.. as a PDF file with a correct cross-reference table; 1 is the catalog."""
    out = b"%PDF-1.4\n"
    offsets = []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % at for at in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return out


def text_page(rng: random.Random, lines: int = 40) -> bytes:
    """One page of made-up words, `lines` lines of about 80 characters."""
    words = (
        "river stone lantern kettle harbour meadow orchard bridge "
        "ferry candle ladder teapot acorn pebble feather valo"
    ).split()
    ops = [b"BT /F1 9 Tf 40 760 Td 11 TL"]
    for _ in range(lines):
        line = " ".join(rng.choice(words) for _ in range(12))
        ops.append(b"(%s) Tj T*" % line.encode("ascii"))
    ops.append(b"ET")
    return b"\n".join(ops)


def pdf_of_pages(pages: int, seed: int) -> bytes:
    """A made-up text PDF of `pages` pages, each also drawing a 64 KB made-up picture."""
    rng = random.Random(seed)  # noqa: S311 - made-up test data
    return build_pdf([text_page(rng) for _ in range(pages)], image=rng.randbytes(256 * 256))


def bomb_pdf(streams: int = 5, each_mb: int = 70) -> bytes:
    """One page whose content is `streams` streams, each inflating to `each_mb` MB of white
    space, just under pypdf's own 75 MB inflate limit. pypdf joins a page's streams into one, so
    the reading child goes past its memory cap. Deflated a MB at a time, so the host never holds
    the inflated bytes."""
    z = zlib.compressobj(9)
    stream = b"".join(z.compress(b" " * 1_000_000) for _ in range(each_mb)) + z.flush()
    head = b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(stream)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents [%s] >>"
        % b" ".join(b"%d 0 R" % (4 + i) for i in range(streams)),
        *[head + stream + b"\nendstream"] * streams,
    ]
    return _pdf_file(objects)


def photo(size: int, seed: int, kind: str = "jpg") -> bytes:
    rng = random.Random(seed)  # noqa: S311 - made-up test data
    magic = b"\xff\xd8\xff\xe0" if kind == "jpg" else b"\x89PNG\r\n\x1a\n"
    return magic + rng.randbytes(size - len(magic))


def docx_of(xml_body: bytes) -> bytes:
    w = b"http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    xml = b'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="' + w + b'"><w:body>'
    xml += xml_body + b"</w:body></w:document>"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", b"<Types/>")
        z.writestr("word/document.xml", xml)
    return buf.getvalue()


def docx_full() -> bytes:
    """A Word file holding exactly the 1,000,000 characters a reader keeps (Urdu and Finnish
    made-up words), the largest text the child ever hands back (Task 5 M4)."""
    unit = "پانی ہوا valo yö "
    text = (unit * (1_000_000 // len(unit) + 1))[:1_000_000]
    return docx_of(b"<w:p><w:r><w:t>" + text.encode("utf-8") + b"</w:t></w:r></w:p>")


def docx_hostile() -> bytes:
    """One element with about 2.4 million attributes in 29 MB of XML: under the 30 MB part cap,
    it pushes the Word child to its own memory cap."""
    attrs = b"".join(b' a%d="1"' % i for i in range(2_400_000))
    return docx_of(b"<w:p" + attrs + b"><w:r><w:t>made-up</w:t></w:r></w:p>")


def backlog_corpus(root: Path, seed: int, notes: int, media: int) -> int:
    """`notes` made-up notes (make_corpus, with its awkward files) and `media` made-up PDFs and
    photos: half each, the first PDF 30 pages and the first photo 12 MB. Returns the count."""
    facts = make_corpus(root, notes=notes, files=0, seed=seed)
    rng = random.Random(seed)  # noqa: S311 - made-up test data
    docs = root / "documents"
    docs.mkdir()
    pics = root / "photos"
    pics.mkdir()
    for i in range(media // 2):
        pages = 30 if i == 0 else rng.randint(1, 8)
        (docs / f"made-up document {i}.pdf").write_bytes(pdf_of_pages(pages, seed + i))
    for i in range(media - media // 2):
        size = 12 * MB if i == 0 else rng.randint(MB // 5, 3 * MB)
        kind = "jpg" if i % 2 == 0 else "png"
        (pics / f"made-up photo {i}.{kind}").write_bytes(photo(size, seed + i, kind))
    return facts.files + media


# Runs in the api's container: every database opened read-only.
WRITER_CHECK = """
import json, sys
from pathlib import Path
from clear.db import open_db
h = open_db(Path('/data/holdings/holdings.db'), readonly=True)
o = open_db(Path('/data/ops/ops.db'), readonly=True)
windows = json.loads(sys.argv[1])
def one(conn, sql, *args):
    return conn.execute(sql, args).fetchone()[0]
def by(conn, sql):
    return dict(conn.execute(sql).fetchall())
out = {"proposals": by(h, "SELECT status, count(*) FROM proposal GROUP BY status"),
       "facts": one(h, "SELECT count(*) FROM fact"),
       "states": by(h, "SELECT status, count(*) FROM interpret_state GROUP BY status"),
       "readings": one(h, "SELECT count(*) FROM reading")}
half, sizes = [], {}
for pid, status, body in h.execute("SELECT id, status, body FROM proposal"):
    n = h.execute("SELECT count(*) FROM fact WHERE proposal_id = ?", (pid,)).fetchone()[0]
    try:
        ops = json.loads(body).get("operations", [])
    except (ValueError, AttributeError):
        ops = []
    adds = sum(1 for op in ops if isinstance(op, dict) and op.get("op") == "add_fact")
    if status in ("applied", "superseded") and n != adds:
        half.append([pid, status, n, adds])
    if status in ("rejected", "reverted") and n:
        half.append([pid, status, n, 0])
    if status == "applied":
        sizes[n] = sizes.get(n, 0) + 1
out["half_applied"] = half[:20]
out["half_applied_count"] = len(half)
out["facts_per_applied"] = sizes
out["orphan_facts"] = h.execute(
    "SELECT count(*) FROM fact f LEFT JOIN item i ON i.id = f.item_id "
    "LEFT JOIN proposal p ON p.id = f.proposal_id WHERE i.id IS NULL OR p.id IS NULL"
).fetchone()[0]
out["facts_not_applied"] = h.execute(
    "SELECT count(*) FROM fact f JOIN proposal p ON p.id = f.proposal_id "
    "WHERE p.status NOT IN ('applied', 'superseded')"
).fetchone()[0]
out["waiting"] = [list(r) for r in h.execute(
    "SELECT item_id, attempts, next_try_at, reason FROM interpret_state WHERE status = 'waiting'"
).fetchall()][:50]
out["model_calls"] = dict(o.execute(
    "SELECT point || ' ' || outcome || ' ' || coalesce(error_class, '-'), count(*) "
    "FROM model_call GROUP BY 1").fetchall())
out["derive_calls"] = one(o, "SELECT count(*) FROM model_call WHERE point = 'derive'")
out["calls_total"] = one(o, "SELECT count(*) FROM model_call")
WINDOW = (
    "SELECT count(*), coalesce(sum((SELECT count(*) FROM fact f WHERE f.proposal_id = p.id)), 0) "
    "FROM proposal p WHERE status IN ('applied', 'superseded') "
    "AND created_at >= ? AND created_at < ?"
)
out["applied_in"] = {
    name: list(h.execute(WINDOW, (a, b)).fetchone()) for name, (a, b) in windows.items()
}
print(json.dumps(out))
"""


def iso(unix: float) -> str:
    return datetime.fromtimestamp(unix, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def writer_check(s: Stack, windows: dict[str, tuple[float, float]] | None = None) -> dict[str, Any]:
    spans = {k: (iso(a), iso(b)) for k, (a, b) in (windows or {}).items()}
    done = s.compose("exec", "-T", "api", "python", "-c", WRITER_CHECK, json.dumps(spans))
    assert done.returncode == 0, done.stdout + done.stderr
    result: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return result


def worker_container(s: Stack) -> str:
    cid = s.compose("ps", "-a", "-q", "worker").stdout.strip()
    assert cid, "no worker container"
    return cid


def restarts(s: Stack) -> tuple[int, str]:
    """(RestartCount, StartedAt) of the worker's container."""
    out = docker("inspect", "-f", "{{.RestartCount}} {{.State.StartedAt}}", worker_container(s))
    count, started = out.stdout.split()
    return int(count), started


def oom_kills(s: Stack) -> int:
    """oom_kill in the worker container's own cgroup: processes the kernel killed in it."""
    done = s.exec("worker", "cat /sys/fs/cgroup/memory.events")
    assert done.returncode == 0, done.stderr
    return int(dict(line.split() for line in done.stdout.splitlines())["oom_kill"])


def import_backlog(stub: StubStack, src: Path, name: str) -> subprocess.CompletedProcess[str]:
    done = stub.stack.run_import(src, "run", "--name", name, "--layer", "own", "--yes")
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
    queued = stub.stack.clear("api", "interpret", "queue", "--all")
    assert queued.returncode == 0, queued.stdout + queued.stderr
    print(f"queue --all: {queued.stdout.strip()}", flush=True)
    return done


def worker_lock_messages(s: Stack, *outputs: str) -> dict[str, int]:
    found = {
        svc: sum(count_in_logs(s, svc, n) for n in WORKER_LOCK_NEEDLES)
        for svc in ("api", "worker", "backup")
    }
    found["import"] = sum(o.count(n) for o in outputs for n in WORKER_LOCK_NEEDLES)
    return found


@pytest.fixture
def writer(built: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[StubStack]:
    """A throwaway stack of its own whose worker talks to the fast stub. A cap of $50 the stub's
    $0.0001 a call never reaches."""
    wait_for_memory("the stack")
    # CLEAR_TEST_WORKER_MEM (say "512m") lifts the worker's limit for one measuring run, so a
    # peak is not cut off at the limit it is meant to size.
    mem = os.environ.get("CLEAR_TEST_WORKER_MEM") or None
    tmp = tmp_path_factory.mktemp("writer-stack")
    with stub_stack(tmp, cap_usd=50.0, worker_mem=mem) as stub:
        stub.scenario(**STUB_FAST, reading=READING)
        yield stub


@pytest.mark.pc
def test_nfr_1_1_capture_unblocked_while_the_worker_applies(
    writer: StubStack, tmp_path: Path
) -> None:
    s = writer.stack
    seed = seed_from_env()
    src, further = tmp_path / "backlog", tmp_path / "further"
    files = backlog_corpus(src, seed, BACKLOG_NOTES, BACKLOG_MEDIA)
    more = make_corpus(further, notes=60, files=5, seed=seed + 1)
    assert more.files == FURTHER_FILES
    print(f"backlog: {files} files; further import: {more.files} files", flush=True)
    free_backlog = wait_for_memory("the backlog import")
    began = time.time()
    first = import_backlog(writer, src, f"backlog {uuid.uuid4().hex[:6]}")
    backlog_import_s = time.time() - began
    shutil.rmtree(src, ignore_errors=True)
    free_before = wait_for_memory("the load")
    evidence = tmp_path / "load"
    evidence.mkdir()
    load = start_load(s, evidence, seed)
    load_began = time.time()
    watch = Watch(s, load)
    imp: ImportRun | None = None
    try:
        pause(WRITER_WARM_S, load)
        imp = start_import(s, further, f"further {uuid.uuid4().hex[:6]}")
        code = imp.wait()
        assert imp.ended is not None
        pause(AFTER_WRITERS_S, load)
        assert load.proc.poll() is None, "the load stopped on its own"
        load_ended = time.time()
        load.stop()
    finally:
        watch.stop()
        load.kill()
        if imp is not None and imp.proc.poll() is None:
            imp.proc.kill()
    shutil.rmtree(further, ignore_errors=True)
    print(imp.output[-2000:])
    two = capture_times(load, load_began, imp.began)
    three = capture_times(load, imp.began, imp.ended + AFTER_WRITERS_S)
    whole = capture_times(load, load_began, math.inf)
    windows = {
        "two_writers": (load_began, imp.began),
        "three_writers": (imp.began, imp.ended + AFTER_WRITERS_S),
        "whole_load": (load_began, load_ended),
    }
    work = writer_check(s, windows)
    acked, missing, wrong = check_acknowledged(s, load)
    checked = check_stores(s, "api", load.prefix, STORES)
    checked |= check_stores(s, "worker", load.prefix, ("index",))
    locks = worker_lock_messages(s, imp.output, first.stdout + first.stderr)
    final_backup = s.clear("backup", "backup-now")
    final_drill = s.clear("backup", "restore-drill")
    limit = compose_worker_limit_mb(s)
    summary: dict[str, Any] = {
        "seed": seed,
        "worker_mem_limit_mb": limit,
        "host_free_gib_before_backlog_import": round(free_backlog, 2),
        "host_free_gib_before_load": round(free_before, 2),
        "lowest_host_free_mb": round(watch.lowest_free / 2**20),
        "backlog_files": files,
        "backlog_import_s": round(backlog_import_s, 1),
        "further_import_exit": code,
        "further_import_s": round(imp.ended - imp.began, 1),
        "two_writers_s": round(imp.began - load_began, 1),
        "capture_two_writers": {k: latency(v) for k, v in two.items()},
        "capture_three_writers": {k: latency(v) for k, v in three.items()},
        "capture_whole": {k: latency(v) for k, v in whole.items()},
        "worker": work,
        "acknowledged": acked,
        "missing": missing,
        "wrong_bytes": wrong,
        "lock_messages": locks,
        "stores": checked,
        "peak_mb": {k: watch.peak_mb(k) for k in ("api", "worker", "import", "openrouter-stub")},
        "final_backup": (final_backup.returncode, final_backup.stdout.strip()[-300:]),
        "final_drill": (final_drill.returncode, final_drill.stdout.strip()[-300:]),
    }
    write_summary(tmp_path, summary)

    assert code == 0, imp.output
    assert two["text"] and two["file"] and three["text"] and three["file"]
    for window in (two, three, whole):
        assert p95(window["text"]) < NFR_1_1_P95_S, summary
        assert p95(window["file"]) < NFR_1_1_P95_S, summary
    # The worker really wrote alongside: proposals applied in both windows.
    assert work["applied_in"]["two_writers"][0] > 0, work
    assert work["applied_in"]["three_writers"][0] > 0, work
    assert not missing, missing
    assert not wrong, wrong
    assert not any(locks.values()), locks
    for store in (*STORES, "index"):
        assert checked[store]["integrity"] == ["ok"], (store, checked[store])
    assert checked["audit"]["verify"] is None
    assert work["half_applied_count"] == 0, work["half_applied"]
    assert work["orphan_facts"] == 0 and work["facts_not_applied"] == 0, work
    assert final_backup.returncode == 0, final_backup.stdout + final_backup.stderr
    assert final_drill.returncode == 0, final_drill.stdout + final_drill.stderr


@pytest.mark.pc
def test_killed_worker_loses_nothing(writer: StubStack, tmp_path: Path) -> None:
    s = writer.stack
    seed = seed_from_env()
    rng = random.Random(seed)  # noqa: S311 - test schedule, not security
    src = tmp_path / "backlog"
    files = backlog_corpus(src, seed, BACKLOG_NOTES, BACKLOG_MEDIA)
    free_before = wait_for_memory("the backlog import")
    import_backlog(writer, src, f"backlog {uuid.uuid4().hex[:6]}")
    shutil.rmtree(src, ignore_errors=True)
    kills: list[dict[str, Any]] = []
    for n in range(KILLS):
        time.sleep(rng.uniform(*KILL_GAP_S))
        before = writer_check(s)
        cid = worker_container(s)
        killed = docker("kill", cid)
        assert killed.returncode == 0, killed.stderr
        code = docker("wait", cid).stdout.strip()  # returns once it has stopped
        # Docker does not restart a container killed by hand; start it, as test_durability does.
        started = s.compose("start", "worker")
        assert started.returncode == 0, started.stderr
        deadline = time.monotonic() + 60
        while docker("inspect", "-f", "{{.State.Running}}", cid).stdout.strip() != "true":
            assert time.monotonic() < deadline, "the worker did not come back after the kill"
            time.sleep(0.5)
        kills.append({
            "round": n + 1, "exit": code, "applied_before": before["proposals"].get("applied", 0),
            "states_before": before["states"],
        })  # fmt: skip
        print(f"kill {n + 1}: exit {code}; {before['states']}", flush=True)
    killed_waiting = {row[0] for row in writer_check(s)["waiting"] if row[3]}
    # Every item the kills left waiting is read again once its wait is over: nothing is stuck.
    deadline = time.monotonic() + DRAIN_S
    while True:
        now = writer_check(s)
        if not now["states"].get("waiting"):
            break
        assert time.monotonic() < deadline, now["waiting"]
        time.sleep(15)
    final = writer_check(s)
    checked = check_stores(s, "api", "none", STORES)
    locks = worker_lock_messages(s)
    summary = {
        "seed": seed,
        "host_free_gib_before": round(free_before, 2),
        "backlog_files": files,
        "kills": kills,
        "left_waiting_with_a_reason_after_the_kills": len(killed_waiting),
        "final": final,
        "lock_messages": locks,
        "stores": checked,
        "restart_count": restarts(s)[0],
    }
    write_summary(tmp_path, summary)

    assert all(k["exit"] == "137" for k in kills), kills
    assert final["half_applied_count"] == 0, final["half_applied"]
    assert final["orphan_facts"] == 0 and final["facts_not_applied"] == 0, final
    assert not final["states"].get("waiting"), final["waiting"]
    assert final["derive_calls"] >= sum(final["proposals"].values()), final
    assert final["proposals"].get("applied", 0) > 0
    assert not any(locks.values()), locks
    for store in STORES:
        assert checked[store]["integrity"] == ["ok"], (store, checked[store])
    assert checked["audit"]["verify"] is None


# --- step 4: the worker's memory, and each reading child at its cap (pre-flight F17) ----------

# Runs in the worker's container: one reading child, by the worker's own command and caps, on a
# made-up file sent on stdin. Reports the child's peak resident memory, its exit, the size of
# the temporary output it left (Task 5 M4) and any OOM kill in the container meanwhile.
CHILD_PROBE = """
import base64, json, resource, subprocess, sys, tempfile, time
from pathlib import Path
from clear.interpret.readers import child_command
kind = sys.argv[1]
def oom():
    return int(dict(l.split() for l in open('/sys/fs/cgroup/memory.events'))['oom_kill'])
data = base64.b64decode(sys.stdin.buffer.read())
src = tempfile.NamedTemporaryFile(suffix='.' + kind, delete=False)
src.write(data); src.close()
del data
before = oom()
started = time.monotonic()
with tempfile.TemporaryFile() as out:
    try:
        rc = subprocess.run(child_command(kind, Path(src.name)), env={'LANG': 'C.UTF-8'},
                            stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL,
                            timeout=90).returncode
    except subprocess.TimeoutExpired:
        rc = 'timeout'
    size = out.seek(0, 2)
seconds = time.monotonic() - started
Path(src.name).unlink()
print(json.dumps({'rc': rc, 'child_max_rss_mb': round(resource.getrusage(
    resource.RUSAGE_CHILDREN).ru_maxrss / 1024, 1), 'out_bytes': size,
    'oom_kills': oom() - before, 'seconds': round(seconds, 2)}))
"""

# The worker container's memory, from its own cgroup, every 0.1 s: memory.current and anon.
SAMPLER = (
    "rm -f /tmp/sampler-stop; while [ ! -e /tmp/sampler-stop ]; do "
    "echo $(cat /sys/fs/cgroup/memory.current) "
    "$(grep -E '^anon ' /sys/fs/cgroup/memory.stat | cut -d' ' -f2); sleep 0.1; done"
)


class CgroupSampler:
    """Reads SAMPLER's lines in a thread, stamped on arrival; also `docker stats` about once a
    second, as the brief asks, in a second thread."""

    def __init__(self, s: Stack) -> None:
        self.s = s
        self.samples: list[tuple[float, int, int]] = []
        self.stats: list[tuple[float, float]] = []
        compose = ["docker", "compose", "-p", s.name, *s.files]
        self.proc = subprocess.Popen(  # noqa: S603
            [*compose, "exec", "-T", "worker", "sh", "-c", SAMPLER],
            cwd=ROOT, env=s.env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )  # fmt: skip
        self._stop = threading.Event()
        self._threads = [
            threading.Thread(target=self._read, daemon=True),
            threading.Thread(target=self._stats, daemon=True),
        ]
        for t in self._threads:
            t.start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            parts = line.split()
            if len(parts) == 2:
                self.samples.append((time.time(), int(parts[0]), int(parts[1])))

    def _stats(self) -> None:
        name = worker_container(self.s)
        while not self._stop.is_set():
            out = docker("stats", "--no-stream", "--format", "{{.MemUsage}}", name).stdout
            if out.strip():
                self.stats.append((time.time(), to_bytes(out.split("/")[0])))
            self._stop.wait(0.5)

    def peak(self, a: float, b: float) -> dict[str, float]:
        inside = [x for x in self.samples if a <= x[0] <= b]
        stats = [v for t, v in self.stats if a <= t <= b]
        return {
            "cgroup_current_mb": round(max((x[1] for x in inside), default=0) / MB, 1),
            "cgroup_anon_mb": round(max((x[2] for x in inside), default=0) / MB, 1),
            "docker_stats_mb": round(max(stats, default=0) / MB, 1),
            "samples": len(inside),
        }

    def stop(self) -> None:
        """The loop ends itself on a stop file: killing `docker compose exec` on Windows leaves
        its plugin process holding the pipe."""
        self._stop.set()
        self.s.exec("worker", "touch /tmp/sampler-stop")
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        for t in self._threads:
            t.join(timeout=10)


def probe_child(s: Stack, kind: str, data: bytes) -> dict[str, Any]:
    done = s.compose(
        "exec", "-T", "worker", "python", "-c", CHILD_PROBE, kind,
        input_text=base64.b64encode(data).decode("ascii"),
    )  # fmt: skip
    assert done.returncode == 0, done.stdout + done.stderr
    result: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return result


def compose_worker_limit_mb(s: Stack) -> float:
    done = s.compose("config", "--format", "json")
    assert done.returncode == 0, done.stderr
    return int(json.loads(done.stdout)["services"]["worker"]["mem_limit"]) / MB


def worker_mem_limit(peak_mb: float) -> int:
    """Step 4: twice the peak, rounded up to the next 32 MB, never below 96 MB. In MB."""
    return max(96, math.ceil(2 * peak_mb / 32) * 32)


def _capture_file(c: httpx.Client, name: str, media: str, data: bytes) -> str:
    r = c.post("/v1/captures", files={"file": (name, data, media)}, timeout=120)
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


def _place_bytes(s: Stack, media: str, data: bytes) -> str:
    spec = {"locked": False, "media_type": media, "data": base64.b64encode(data).decode()}
    script = PLACE.replace("max_bytes=10**7", "max_bytes=10**8")
    done = s.compose("exec", "-T", "api", "python", "-c", script, input_text=json.dumps(spec))
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout.strip().splitlines()[-1]


@pytest.mark.pc
def test_worker_memory_at_the_caps(writer: StubStack, tmp_path: Path) -> None:
    s = writer.stack
    c = s.client()
    free_before = wait_for_memory("the memory measurement")
    pdf30 = pdf_of_pages(30, 30)
    files: list[tuple[str, str, bytes, str]] = [  # (name, media type, bytes, expected state)
        ("pdf_30_pages", "application/pdf", pdf30, "done"),
        ("photo_12_mb", "image/jpeg", photo(12 * MB, 12), "done"),
        ("image_20_mib", "image/png", photo(SEND_CAP, 20, "png"), "done"),
        ("audio_20_mib", "audio/mp4", b"made-up m4a " + bytes(SEND_CAP - 12), "done"),
        ("pdf_bomb", "application/pdf", bomb_pdf(), "nothing_to_read"),
        ("docx_full_text", WORD, docx_full(), "done"),
        ("docx_hostile", WORD, docx_hostile(), "nothing_to_read"),
    ]
    sizes = {name: len(data) for name, _, data, _ in files}
    print(f"files: {sizes}", flush=True)
    # The reading children alone, at their caps, in the worker's container (the same cgroup).
    start_restarts = restarts(s)
    children = {
        "pdf_30_pages": probe_child(s, "pdf", pdf30),
        "pdf_bomb": probe_child(s, "pdf", files[4][2]),
        "docx_full_text": probe_child(s, "docx", files[5][2]),
        "docx_hostile": probe_child(s, "docx", files[6][2]),
    }
    print(f"children: {children}", flush=True)
    assert restarts(s) == start_restarts, "a reading child took the worker down"
    # Then the worker itself reads each file, one at a time, while its cgroup is sampled.
    sampler = CgroupSampler(s)
    readings: dict[str, Any] = {}
    try:
        time.sleep(5)
        t = time.time()
        time.sleep(5)
        readings["idle"] = sampler.peak(t, time.time())
        for name, media, data, expected in files:
            killed_before = oom_kills(s)
            began = time.time()
            if media in ("application/pdf", WORD):
                item = _place_bytes(s, media, data)
            else:
                item = _capture_file(c, f"made-up {name}", media, data)

            def settled(item: str = item) -> bool:
                return _interpretation(c, item)["state"] in ("done", "nothing_to_read", "failed")

            _wait(writer, settled, f"reading {name}", deadline_s=240)
            time.sleep(1)
            got = _interpretation(c, item)
            readings[name] = sampler.peak(began, time.time()) | {
                "state": got["state"], "reason": got["reason"], "facts": len(got["facts"]),
                "seconds": round(time.time() - began, 1),
                "oom_kills": oom_kills(s) - killed_before,
            }  # fmt: skip
            print(f"{name}: {readings[name]}", flush=True)
            assert got["state"] == expected, (name, got)
    finally:
        sampler.stop()
    end_restarts = restarts(s)
    summary = {
        "host_free_gib_before": round(free_before, 2),
        "worker_mem_limit_mb": compose_worker_limit_mb(s),
        "file_bytes": sizes,
        "children_alone": children,
        "worker_reading": readings,
        "restarts": [start_restarts, end_restarts],
        "oom_kills_in_worker_cgroup": oom_kills(s),
        "proposed_mem_limit_mb": worker_mem_limit(
            max(v["cgroup_current_mb"] for k, v in readings.items() if k != "idle")
        ),
    }
    write_summary(tmp_path, summary)
    # Each child ends inside its caps, and none takes the worker with it (pre-flight F17).
    assert end_restarts == start_restarts, "the worker's container restarted"
    assert children["docx_hostile"]["rc"] == 3, children  # its own cap: "too large"
    assert children["pdf_30_pages"]["rc"] == 0 and children["docx_full_text"]["rc"] == 0


# Runs in the worker's container, as a reading child would: marked first for the OOM killer
# (oom_score_adj 1000), with or without the PDF child's address-space cap, it then asks for more
# memory than the container has. Prints how it ended; a kill by the kernel prints nothing.
GREEDY = """
import resource, sys
from clear.interpret.readers import PDF_CHILD_MEMORY
with open('/proc/self/oom_score_adj', 'w') as f:
    f.write('1000')
if sys.argv[1] == 'capped':
    resource.setrlimit(resource.RLIMIT_AS, (PDF_CHILD_MEMORY, PDF_CHILD_MEMORY))
held = []
try:
    for _ in range(64):  # 64 x 8 MiB = 512 MiB, past the worker's whole limit
        held.append(bytearray(8 * 1024 * 1024))
except MemoryError:
    print('memory-error', len(held) * 8)
    sys.exit(3)
print('never-stopped')
"""


@pytest.mark.pc
def test_f17_at_the_final_caps_a_child_dies_not_the_worker(writer: StubStack) -> None:
    """Pre-flight F17 at the limits set: with the worker holding what it keeps after a send at
    the cap, a child past the container's limit is the one the kernel kills, and a child under
    the PDF cap stops at that cap by itself. The worker goes on reading."""
    s = writer.stack
    c = s.client()
    wait_for_memory("the F17 check")
    voice = b"made-up m4a " + bytes(SEND_CAP - 12)
    first = _capture_file(c, "made-up voice note", "audio/mp4", voice)
    _wait(writer, lambda: _interpretation(c, first)["state"] == "done", "the voice note")
    before, killed = restarts(s), oom_kills(s)
    capped = s.compose("exec", "-T", "worker", "python", "-c", GREEDY, "capped")
    print(f"capped child: rc {capped.returncode}, {capped.stdout.strip()}", flush=True)
    assert capped.returncode == 3 and capped.stdout.startswith("memory-error"), capped.stdout
    assert oom_kills(s) == killed  # its own cap stopped it, before the container's limit
    greedy = s.compose("exec", "-T", "worker", "python", "-c", GREEDY, "uncapped")
    print(f"uncapped child: rc {greedy.returncode}, oom kills +{oom_kills(s) - killed}", flush=True)
    assert greedy.returncode == 137 and "never-stopped" not in greedy.stdout, greedy.stdout
    assert oom_kills(s) == killed + 1
    assert restarts(s) == before, "the worker's container restarted"
    note = c.post("/v1/captures", data={"text": "Made-up note after the kill, about Tampere."})
    assert note.status_code == 201, note.text
    item = str(note.json()["id"])
    _wait(writer, lambda: _interpretation(c, item)["state"] == "done", "a note after the kill")
    assert restarts(s) == before
