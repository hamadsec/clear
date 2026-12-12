import hashlib
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import pytest
from fastapi.testclient import TestClient

from clear.artifacts import ArtifactStore
from clear.items import ItemStore


def raise_oserror(message: str) -> Callable[..., NoReturn]:
    def broken(*args: Any, **kwargs: Any) -> NoReturn:
        raise OSError(28, message)

    return broken


def _files_under(folder: Path) -> list[Path]:
    return [p for p in folder.rglob("*") if p.is_file()] if folder.exists() else []


def test_fr_1_1_text_capture(client: TestClient) -> None:
    r = client.post("/v1/captures", data={"text": "Call the dentist"})
    assert r.status_code == 201 and r.json()["layer"] == "own" and r.json()["form"] == "text"
    assert client.get(f"/v1/items/{r.json()['id']}").json()["text"] == "Call the dentist"


def test_fr_1_2_and_1_5_photo_and_voice_come_back_exactly(client: TestClient) -> None:
    for name, mt, form in (("p.heic", "image/heic", "image"), ("v.m4a", "audio/mp4", "audio")):
        body = os.urandom(300_000)
        r = client.post("/v1/captures", files={"file": (name, body, mt)})
        assert r.status_code == 201 and r.json()["form"] == form
        o = client.get(f"/v1/items/{r.json()['id']}/original")
        assert o.content == body and o.headers["content-type"] == mt


def test_fr_1_6_nothing_but_the_content_is_required(client: TestClient) -> None:
    # The two calls above carry no other field: text alone, or a file alone, is enough.
    t = client.post("/v1/captures", data={"text": "only text"})
    f = client.post("/v1/captures", files={"file": ("p.jpg", b"jpeg bytes", "image/jpeg")})
    for r in (t, f):
        assert r.status_code == 201, r.text
        item = r.json()
        assert item["layer"] == "own" and item["origin"] == "capture"
        assert item["actor"] == "owner" and item["client_capture_id"] is None
        assert item["captured_at"] == item["recorded_at"] and item["captured_at"].endswith("Z")
    assert t.json()["media_type"] == "text/plain; charset=utf-8"
    assert f.json()["byte_size"] == len(b"jpeg bytes")


def test_fr_1_8_mixed_languages_unchanged(client: TestClient) -> None:
    text = "Buy milk - Osta maitoa ja leipää - دودھ اور روٹی خریدیں\n  trailing spaces kept  "
    r = client.post("/v1/captures", data={"text": text})
    assert r.status_code == 201
    assert client.get(f"/v1/items/{r.json()['id']}").json()["text"] == text


def test_fr_11_4_locked_capture_lands_only_in_the_locked_store(
    client: TestClient, data_root: Path
) -> None:
    r = client.post("/v1/captures", data={"text": "the secret", "locked": "true"})
    assert r.json()["layer"] == "locked"
    assert all(
        b"the secret" not in p.read_bytes()  # the database, its -wal file, everything
        for p in (data_root / "holdings").rglob("*")
        if p.is_file()
    )
    assert client.get(f"/v1/items/{r.json()['id']}").json()["text"] == "the secret"


def test_locked_file_goes_to_the_locked_artifact_folder(
    client: TestClient, data_root: Path
) -> None:
    body = os.urandom(50_000)
    r = client.post(
        "/v1/captures", data={"locked": "true"}, files={"file": ("p.png", body, "image/png")}
    )
    assert r.status_code == 201 and r.json()["layer"] == "locked"
    d = hashlib.sha256(body).hexdigest()
    locked_file = data_root / "locked" / "artifacts-locked" / d[0:2] / d[2:4] / d
    assert locked_file.read_bytes() == body
    assert all(body not in p.read_bytes() for p in _files_under(data_root / "holdings"))
    assert client.get(f"/v1/items/{r.json()['id']}/original").content == body


def test_fr_21_12_resent_capture_is_stored_once(client: TestClient) -> None:
    a = client.post("/v1/captures", data={"text": "x", "client_capture_id": "k1"})
    b = client.post("/v1/captures", data={"text": "x", "client_capture_id": "k1"})
    assert (a.status_code, b.status_code) == (201, 200) and a.json()["id"] == b.json()["id"]
    assert len(client.get("/v1/items").json()["items"]) == 1


def test_resend_is_recognised_across_the_two_stores(client: TestClient) -> None:
    a = client.post("/v1/captures", data={"text": "x", "locked": "true", "client_capture_id": "k2"})
    b = client.post("/v1/captures", data={"text": "x", "client_capture_id": "k2"})
    assert (a.status_code, b.status_code) == (201, 200)
    assert b.json()["id"] == a.json()["id"] and b.json()["layer"] == "locked"
    assert len(client.get("/v1/items").json()["items"]) == 1


def test_resent_file_is_drained_and_not_stored_again(client: TestClient, data_root: Path) -> None:
    first = os.urandom(10_000)
    a = client.post(
        "/v1/captures",
        data={"client_capture_id": "k3"},
        files={"file": ("p.jpg", first, "image/jpeg")},
    )
    b = client.post(
        "/v1/captures",
        data={"client_capture_id": "k3"},
        files={"file": ("p.jpg", os.urandom(10_000), "image/jpeg")},
    )
    assert (a.status_code, b.status_code) == (201, 200) and a.json()["id"] == b.json()["id"]
    assert [p.name for p in _files_under(data_root / "holdings" / "artifacts")] == [
        hashlib.sha256(first).hexdigest()
    ]


def test_nfr_2_1_write_failure_is_not_saved(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ArtifactStore, "put", raise_oserror("No space left on device"))
    r = client.post("/v1/captures", files={"file": ("p.jpg", b"abc", "image/jpeg")})
    assert r.status_code == 503 and r.json()["error"]["code"] == "storage_unavailable"
    assert client.get("/v1/items").json()["items"] == []


def test_failed_database_write_is_not_saved(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def locked_db(*args: Any, **kwargs: Any) -> NoReturn:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ItemStore, "insert", locked_db)
    r = client.post("/v1/captures", data={"text": "will not be kept"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "storage_unavailable"
    assert client.get("/v1/items").json()["items"] == []


def test_invalid_captures(client: TestClient, data_root: Path) -> None:
    both = client.post(
        "/v1/captures", data={"text": "x"}, files={"file": ("p.jpg", b"abc", "image/jpeg")}
    )
    neither = client.post("/v1/captures", data={"locked": "true"})
    blank = client.post("/v1/captures", data={"text": "   "})
    pdf = client.post("/v1/captures", files={"file": ("a.pdf", b"%PDF-1.7", "application/pdf")})
    assert [r.status_code for r in (both, neither, blank, pdf)] == [422, 422, 422, 415]
    assert [r.json()["error"]["code"] for r in (both, neither, blank, pdf)] == [
        "invalid_capture",
        "invalid_capture",
        "invalid_capture",
        "unsupported_type",
    ]
    assert all(r.json()["error"]["message"] for r in (both, neither, blank, pdf))
    assert client.get("/v1/items").json()["items"] == []
    assert _files_under(data_root / "holdings" / "artifacts") == []


def test_bad_fields_are_invalid_captures(client: TestClient) -> None:
    for fields in (
        {"text": "x", "captured_at": "yesterday"},
        {"text": "x", "captured_at": "2026-12-01T10:00:00"},  # no timezone
        {"text": "x", "client_capture_id": "k" * 65},
        {"text": "x", "locked": "perhaps"},
        {"text": "x", "colour": "blue"},
    ):
        r = client.post("/v1/captures", data=fields)
        assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_capture"), fields
    assert client.get("/v1/items").json()["items"] == []


def test_captured_at_is_kept_in_utc(client: TestClient) -> None:
    r = client.post(
        "/v1/captures",
        data={
            "text": "x",
            "captured_at": "2026-12-01T12:30:00+02:00",
            "client_capture_id": "k" * 64,
        },
    )
    assert r.status_code == 201
    assert r.json()["captured_at"] == "2026-12-01T10:30:00.000000Z"


def test_fields_after_the_file_are_refused(client: TestClient, data_root: Path) -> None:
    boundary = "b0undary"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="p.jpg"\r\n'
        "Content-Type: image/jpeg\r\n\r\n"
        "jpeg bytes\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="locked"\r\n\r\n'
        "true\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    r = client.post(
        "/v1/captures",
        content=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_capture")
    assert "before the file" in r.json()["error"]["message"]
    assert client.get("/v1/items").json()["items"] == []
    assert _files_under(data_root / "holdings" / "artifacts") == []


@pytest.mark.config(max_upload_mb=1)
def test_too_large_keeps_nothing(client: TestClient, data_root: Path) -> None:
    r = client.post(
        "/v1/captures", files={"file": ("v.m4a", os.urandom(2 * 1024 * 1024), "audio/mp4")}
    )
    assert (r.status_code, r.json()["error"]["code"]) == (413, "too_large")
    assert _files_under(data_root / "holdings" / "artifacts") == []
    assert client.get("/v1/items").json()["items"] == []


@pytest.mark.config(max_upload_mb=1)
def test_too_large_text_keeps_nothing(client: TestClient) -> None:
    r = client.post("/v1/captures", data={"text": "x" * (2 * 1024 * 1024)})
    assert (r.status_code, r.json()["error"]["code"]) == (413, "too_large")
    assert client.get("/v1/items").json()["items"] == []


def test_out_of_range_captured_at_is_refused_before_anything_is_written(
    client: TestClient, data_root: Path
) -> None:
    r = client.post(
        "/v1/captures",
        data={"captured_at": "0001-01-01T00:00:00+01:00"},
        files={"file": ("p.jpg", b"jpeg bytes", "image/jpeg")},
    )
    assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_capture")
    assert _files_under(data_root / "holdings" / "artifacts") == []
    assert client.get("/v1/items").json()["items"] == []


def test_oversized_part_headers_are_refused(client: TestClient) -> None:
    boundary = "b0undary"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="text"\r\n'
        # Each header is under python-multipart's own 4224-byte limit; together over 8 KiB.
        + "".join(f"X-Pad-{n}: {'p' * 3000}\r\n" for n in range(3))
        + "\r\n"
        "hello\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    r = client.post(
        "/v1/captures",
        content=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_capture")
    assert "headers are too long" in r.json()["error"]["message"]
    assert client.get("/v1/items").json()["items"] == []


@pytest.mark.config(max_upload_mb=1)
def test_resent_file_drain_is_capped(client: TestClient, data_root: Path) -> None:
    a = client.post(
        "/v1/captures",
        data={"client_capture_id": "k4"},
        files={"file": ("p.jpg", b"small", "image/jpeg")},
    )
    b = client.post(
        "/v1/captures",
        data={"client_capture_id": "k4"},
        files={"file": ("p.jpg", os.urandom(2 * 1024 * 1024), "image/jpeg")},
    )
    assert a.status_code == 201
    assert (b.status_code, b.json()["error"]["code"]) == (413, "too_large")
    assert len(client.get("/v1/items").json()["items"]) == 1
    assert len(_files_under(data_root / "holdings" / "artifacts")) == 1


def test_client_disconnect_mid_upload_keeps_nothing(
    client: TestClient,
    data_root: Path,
    audit_rows: Callable[[], list[dict[str, Any]]],
) -> None:
    import asyncio

    cookie = client.cookies["clear_session"]
    boundary = "b0undary"
    first = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="v.m4a"\r\n'
        "Content-Type: audio/mp4\r\n\r\n"
    ).encode() + os.urandom(100_000)
    messages: list[dict[str, Any]] = [
        {"type": "http.request", "body": first, "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent: list[dict[str, Any]] = []
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/v1/captures",
        "raw_path": b"/v1/captures",
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"cookie", f"clear_session={cookie}".encode()),
            (b"content-type", f"multipart/form-data; boundary={boundary}".encode()),
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 443),
    }

    async def receive() -> dict[str, Any]:
        if messages:
            return messages.pop(0)
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(client.app(scope, receive, send))  # type: ignore[arg-type]
    assert not messages  # the whole partial body and the disconnect were consumed
    assert client.get("/v1/items").json()["items"] == []
    assert "capture.create" not in [r["op"] for r in audit_rows()]
    assert _files_under(data_root / "holdings" / "artifacts") == []
