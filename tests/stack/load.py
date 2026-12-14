"""A steady capture load for the stack tests (Task 13): one client, made-up material only.

    python tests/stack/load.py --base URL --log PATH --times PATH --stop PATH --seed N --prefix P

The passphrase is read from the first line of stdin, never from the command line.

Two in three captures are text of 100 to 5,000 characters, one in three is a file of 0.2 to
3 MB of random bytes, one in five is locked. Each has a fresh `client_capture_id`. After each
201 or 200, one line `id sha256 layer kind client_capture_id status attempts` is appended to
the log and flushed: the capture is acknowledged. On a connection error or a 5xx the same
capture is sent again, with the same `client_capture_id`, until it gets 201 or 200. Any other
answer stops the load with exit code 2.

Every attempt that got an answer is appended to the times file: `kind status seconds sent`,
the time from sending the capture to receiving the answer, and the wall-clock time (Unix
seconds) it was sent, so a test can pick the captures made while something else ran.

The load stops between captures once the stop file exists, so it never leaves a capture
half-sent: every capture it began is either acknowledged or still being re-sent.
"""

import argparse
import hashlib
import random
import string
import sys
import time
from pathlib import Path
from typing import Any, TextIO

import httpx

MB = 1024 * 1024
RESEND_PAUSE_S = 0.25
GIVE_UP_AFTER_S = 300.0  # one capture re-sent for this long means the api is not coming back
WORDS = string.ascii_letters + string.digits + "      .,éü"


def sign_in(base: str, passphrase: str) -> str:
    deadline = time.monotonic() + GIVE_UP_AFTER_S
    while True:
        try:
            r = httpx.post(f"{base}/v1/session", json={"passphrase": passphrase}, timeout=30)
        except httpx.TransportError:
            r = None
        if r is not None and r.status_code == 204:
            for raw in r.headers.get_list("set-cookie"):
                name, _, rest = raw.partition("=")
                if name.strip() == "clear_session":
                    return rest.split(";", 1)[0]
        if r is not None and r.status_code < 500:
            raise SystemExit(f"sign-in refused: {r.status_code} {r.text}")
        if time.monotonic() > deadline:
            raise SystemExit("sign-in: the api did not answer")
        time.sleep(RESEND_PAUSE_S)


def make_capture(rng: random.Random) -> tuple[str, bytes, bool]:
    """(kind, bytes, locked). Text is UTF-8; its sha256 is that of the returned text."""
    locked = rng.random() < 0.2
    if rng.random() < 1 / 3:
        size = rng.randint(int(0.2 * MB), 3 * MB)
        return "file", rng.randbytes(size), locked
    length = rng.randint(100, 5000)
    text = "".join(rng.choice(WORDS) for _ in range(length))
    return "text", text.encode("utf-8"), locked


def send(
    c: httpx.Client, kind: str, data: bytes, locked: bool, ccid: str, times: TextIO
) -> tuple[dict[str, Any], int, int]:
    """Send until 201 or 200. Returns (body, final status, attempts)."""
    fields = {"client_capture_id": ccid, "locked": "true" if locked else "false"}
    deadline = time.monotonic() + GIVE_UP_AFTER_S
    attempts = 0
    while True:
        attempts += 1
        sent_at = time.time()
        started = time.perf_counter()
        try:
            if kind == "text":
                r = c.post("/v1/captures", data={**fields, "text": data.decode("utf-8")})
            else:
                # Fields before the file: httpx sends `data` parts first.
                r = c.post(
                    "/v1/captures",
                    data=fields,
                    files={"file": ("made-up.png", data, "image/png")},
                )
        except httpx.TransportError:
            r = None
        if r is not None:
            seconds = time.perf_counter() - started
            times.write(f"{kind}\t{r.status_code}\t{seconds:.4f}\t{sent_at:.3f}\n")
            times.flush()
            if r.status_code in (200, 201):
                return r.json(), r.status_code, attempts
            if r.status_code < 500:
                raise SystemExit(f"capture {ccid} refused: {r.status_code} {r.text}")
        if time.monotonic() > deadline:
            raise SystemExit(f"capture {ccid}: the api did not answer for {GIVE_UP_AFTER_S}s")
        time.sleep(RESEND_PAUSE_S)


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--base", required=True)
    p.add_argument("--log", type=Path, required=True)
    p.add_argument("--times", type=Path, required=True)
    p.add_argument("--stop", type=Path, required=True)
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--prefix", required=True)
    args = p.parse_args(argv)
    passphrase = sys.stdin.readline().removesuffix("\n").removesuffix("\r")
    rng = random.Random(args.seed)  # noqa: S311 - made-up test material, not security
    cookie = sign_in(args.base, passphrase)
    n = 0
    with (
        httpx.Client(
            base_url=args.base, headers={"Cookie": f"clear_session={cookie}"}, timeout=60
        ) as c,
        args.log.open("a", encoding="utf-8") as log,
        args.times.open("a", encoding="utf-8") as times,
    ):
        while not args.stop.exists():
            n += 1
            ccid = f"{args.prefix}-{n:06d}"
            kind, data, locked = make_capture(rng)
            body, status, attempts = send(c, kind, data, locked, ccid, times)
            digest = hashlib.sha256(data).hexdigest()
            log.write(
                f"{body['id']}\t{digest}\t{body['layer']}\t{kind}\t{ccid}\t{status}\t{attempts}\n"
            )
            log.flush()
    print(f"load stopped after {n} captures", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
