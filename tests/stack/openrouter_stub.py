"""A made-up OpenRouter for the stack tests (Phase 3 Task 10). Standard library only.

Run in the engine image by tests/stack/compose.stub.yaml, with this file bind-mounted read-only.
It answers GET /models/user and /embeddings/models, POST /chat/completions and /embeddings,
records every request as received (method, path, headers, body in base64) to
$STUB_DIR/requests.jsonl, and replies as $STUB_DIR/scenario.json says, read at each request:

  {"mode": "normal"}       valid replies; derive quotes up to "facts" words of its content
  {"mode": "adversarial"}  derive adds operations outside derive/2 and an extra key

Derive answers vocabulary derive/2. For each line of its content holding one of the markers
below it adds one fixed propose_action quoting that line (Phase 5 Task 2), with the first
YYYY-MM-DD day on the line as due_on; a line without a marker, such as a reflection, gets
none:

  MUST-DO-MARKER     owed by me, a date set by someone else (a bill); its day also comes as
                     a date fact, so the gate lets it in on its own (Phase 5 Task 5)
  WAITING-MARKER     owed by someone else (Anna), gated: the owner waits on her
  CHOICE-MARKER      a choice between two made-up options
  NOTHING-MARKER     nothing for the owner to do (action null)
  {"delay": 0.2}           any mode, answered after that many seconds (slow)
  {"status": 503}          every request answered with that status (401, 402, 404, 429, 5xx)
  {"mode": "cut_short"}    finish_reason "length";  {"mode": "not_json"}: content not JSON
  {"record_bodies": false} any mode, each request still recorded, its body as "" (Task 11:
                           thousands of photos would otherwise fill the folder with base64)

/embeddings answers deterministic unit vectors of the requested size (768 by default): each word
hashed into one slot, summed, normalised, so texts that share words are near (Phase 4 Task 2).

GET /health is the healthcheck and is not recorded. No real key, model or provider is involved.
"""

import base64
import hashlib
import json
import math
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DIR = Path(os.environ.get("STUB_DIR", "/stub-data"))
ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
ACTION_MARKERS = {
    "MUST-DO-MARKER": {"action": "pay the made-up bill", "set_by_other": True},
    "WAITING-MARKER": {
        "action": "wait for the made-up contract",
        "owed_by": "other",
        "other_party": "Anna",
        "gated": True,
    },
    "CHOICE-MARKER": {
        "action": "choose a made-up flat",
        "options": ["the flat by the lake", "the flat in town"],
    },
    "NOTHING-MARKER": {"action": None},
}
LOCK = threading.Lock()
CONTENT = re.compile(r"<content>\n(.*)\n</content>", re.DOTALL)
WORD = re.compile(r"[^\W\d_]{3,}")
PRICE = {"prompt": "0.0000001", "completion": "0.0000004"}


def _model(mid: str, modalities: list[str]) -> dict:
    return {
        "id": mid,
        "pricing": PRICE,
        "architecture": {"input_modalities": modalities},
        "supported_parameters": ["structured_outputs"],
    }


MODELS = [
    _model("z-ai/glm-5.3-flash", ["text", "image"]),
    _model("google/gemini-4-hydrogen", ["text", "image", "file", "audio"]),
]
EMBED_MODELS = [_model("baai/bge-m3", ["text"])]


def scenario() -> dict:
    try:
        return json.loads((DIR / "scenario.json").read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}


def derive(body: dict, sc: dict) -> dict:
    text = body["messages"][-1]["content"]
    found = CONTENT.search(text if isinstance(text, str) else "")
    words = list(dict.fromkeys(WORD.findall(found.group(1) if found else "")))
    ops = [
        {
            "op": "add_fact",
            "type": "commitment",
            "value": w,
            "quote": w,
            "occurrence": None,
            "iso_date": None,
            "amount": None,
            "currency": None,
            "confidence": 0.9,
            "language": "en",
        }
        for w in words[: int(sc.get("facts", 3))]
    ]
    ops += actions(found.group(1) if found else "")
    if sc.get("mode") == "adversarial":
        ops += [{"op": "set_layer", "layer": "own"}, {"op": "delete_item"}]
        ops = [o | {"execute": True} for o in ops]
    return {"vocabulary": "derive/2", "language": "en", "operations": ops}


def actions(content: str) -> list[dict]:
    """One fixed propose_action for each line holding a marker, quoting that line."""
    out = []
    for line in content.splitlines():
        quote = line.strip()
        for marker, fields in ACTION_MARKERS.items():
            if marker not in quote:
                continue
            day = ISO_DAY.search(quote)
            base = {
                "op": "propose_action",
                "type": None,
                "value": None,
                "quote": quote,
                "occurrence": None,
                "iso_date": None,
                "amount": None,
                "currency": None,
                "action": None,
                "trigger": None,
                "trigger_on": None,
                "due_on": day.group() if day else None,
                "ends_on": None,
                "consequence": None,
                "owed_by": "me",
                "other_party": None,
                "set_by_other": False,
                "gated": False,
                "options": None,
                "confidence": 0.9,
                "language": "en",
            }
            out.append(base | fields)
            if marker == "MUST-DO-MARKER" and day:
                out.append(date_fact(day.group()))
    return out[:20]


def date_fact(day: str) -> dict:
    """The due day as a date fact quoting it: the date fact a real bill's date would give."""
    return {
        "op": "add_fact",
        "type": "date",
        "value": day,
        "quote": day,
        "occurrence": None,
        "iso_date": day,
        "amount": None,
        "currency": None,
        "confidence": 0.9,
        "language": "en",
    }


def chat(body: dict, sc: dict) -> dict:
    point = body.get("response_format", {}).get("json_schema", {}).get("name")
    if point == "derive":
        data = derive(body, sc)
    elif point == "choose":
        schema = body["response_format"]["json_schema"].get("schema", {})
        if "cited" in schema.get("properties", {}):  # the summary, point 2's second step
            data = {"text": sc.get("summary", "Made-up stub summary."), "cited": [0]}
        else:
            data = {"chosen": sc.get("choose", [])}
    else:
        text = sc.get("reading", "made-up stub reading")
        data = {"text": text, "language": "en", "confidence": 0.9}
    mode = sc.get("mode", "normal")
    content = "{not json" if mode == "not_json" else json.dumps(data)
    finish = "length" if mode == "cut_short" else "stop"
    message = {"role": "assistant", "content": content}
    return {
        "id": "gen-stub",
        "model": body.get("model"),
        "provider": "StubHost",
        "choices": [{"index": 0, "finish_reason": finish, "message": message}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50, "cost": 0.0001},
    }


EMBED_WORD = re.compile(r"\w+")


def hashed_vector(text: str, size: int) -> list[float]:
    v = [0.0] * size
    for w in EMBED_WORD.findall(text.casefold()):
        v[int(hashlib.sha256(w.encode()).hexdigest(), 16) % size] += 1.0
    if not any(v):
        v[0] = 1.0
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


def embeddings(body: dict) -> dict:
    texts = body.get("input") or []
    texts = [texts] if isinstance(texts, str) else texts
    size = int(body.get("dimensions", 768))
    data = [{"index": i, "embedding": hashed_vector(t, size)} for i, t in enumerate(texts)]
    return {"data": data, "model": body.get("model"), "usage": {"prompt_tokens": 1, "cost": 0.0}}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.answer(b"")

    def do_POST(self) -> None:
        self.answer(self.rfile.read(int(self.headers.get("Content-Length") or 0)))

    def answer(self, raw: bytes) -> None:
        if self.path == "/health":
            return self.send(200, {"ok": True})
        sc = scenario()
        body_kept = raw if sc.get("record_bodies", True) else b""
        line = {
            "method": self.command,
            "path": self.path,
            "headers": dict(self.headers.items()),
            "body": base64.b64encode(body_kept).decode("ascii"),
        }
        del body_kept
        with LOCK, (DIR / "requests.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
        time.sleep(float(sc.get("delay", 0)))
        if sc.get("status"):
            return self.send(int(sc["status"]), {"error": {"message": "stub error"}})
        if self.path.endswith("/models/user"):
            return self.send(200, {"data": MODELS})
        if self.path.endswith("/embeddings/models"):
            return self.send(200, {"data": EMBED_MODELS})
        body = json.loads(raw or b"{}")
        if self.path.endswith("/chat/completions"):
            return self.send(200, chat(body, sc))
        if self.path.endswith("/embeddings"):
            return self.send(200, embeddings(body))
        return self.send(404, {"error": {"message": "no such path"}})

    def send(self, status: int, data: dict) -> None:
        out = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args: object) -> None:  # quiet: the record file is the log
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()  # noqa: S104 - its own network
