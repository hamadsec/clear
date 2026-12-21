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
import time
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.stack.conftest import (
    TEST_CONFIG,
    Stack,
    bring_up,
    make_project,
    require_memory,
)

HERE = Path(__file__).resolve().parent
STUB_SCRIPT = HERE / "openrouter_stub.py"
STUB_OVERRIDE = HERE / "compose.stub.yaml"
STUB_KEY = "made-up-stub-key-not-a-real-one-7702"  # noqa: S105 - made up, throwaway stack
BASE_URL = "http://openrouter-stub:8080/api/v1"
STUB_HOST = "openrouter-stub:8080"
ENDPOINTS = {"/api/v1/chat/completions", "/api/v1/models/user", "/api/v1/embeddings/models"}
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


@pytest.fixture(scope="module")
def stack_with_stub(built: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[StubStack]:
    require_memory()
    tmp = tmp_path_factory.mktemp("stub-stack")
    folder = tmp / "stub-data"
    folder.mkdir()
    folder.chmod(0o777)  # written by uid 10001 inside the stub's container; throwaway folder
    s = make_project(tmp, CLEAR_TEST_STUB_DIR=str(folder), CLEAR_TEST_STUB_SCRIPT=str(STUB_SCRIPT))
    s.files += ["-f", str(STUB_OVERRIDE)]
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
        settings = {k: body[k] for k in ("points", "policy", "layers")} | {"cap_usd": 1.0}
        r = c.put("/v1/settings/interpretation", json=settings)
        assert r.status_code == 200, r.text
        yield stub
    finally:
        s.down()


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
    # The worker's one network is internal and shared with the stub alone: the stub answers,
    # and an address outside fails. Only TCP is opened; no request is sent to either.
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
    assert set(config["services"]["worker"]["networks"]) == {"egress"}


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
