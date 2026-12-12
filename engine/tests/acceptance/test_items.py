import hashlib
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient


def _artifact(data_root: Path, body: bytes) -> Path:
    d = hashlib.sha256(body).hexdigest()
    return data_root / "holdings" / "artifacts" / d[0:2] / d[2:4] / d


def test_con_6_3_damaged_artifact_is_reported_not_served(
    client: TestClient, data_root: Path
) -> None:
    body = os.urandom(20_000)
    i = client.post("/v1/captures", files={"file": ("p.jpg", body, "image/jpeg")}).json()["id"]
    path = _artifact(data_root, body)
    path.write_bytes(body[:-1] + b"!")
    r = client.get(f"/v1/items/{i}/original")
    assert (r.status_code, r.json()["error"]["code"]) == (500, "artifact_damaged")
    path.unlink()
    r = client.get(f"/v1/items/{i}/original")
    assert (r.status_code, r.json()["error"]["code"]) == (500, "artifact_missing")


def test_original_carries_its_digest_as_etag(client: TestClient) -> None:
    body = b"tiny photo"
    i = client.post("/v1/captures", files={"file": ("p.jpg", body, "image/jpeg")}).json()["id"]
    r = client.get(f"/v1/items/{i}/original")
    assert r.headers["etag"] == f'"{hashlib.sha256(body).hexdigest()}"'
    t = client.post("/v1/captures", data={"text": "hei"}).json()["id"]
    r = client.get(f"/v1/items/{t}/original")
    assert r.content == b"hei" and r.headers["content-type"] == "text/plain; charset=utf-8"


def test_fr_8_3_retract_removes_item_and_file(client: TestClient, data_root: Path) -> None:
    body = os.urandom(20_000)
    i = client.post("/v1/captures", files={"file": ("p.jpg", body, "image/jpeg")}).json()["id"]
    assert _artifact(data_root, body).exists()
    assert client.delete(f"/v1/items/{i}").status_code == 204
    r = client.get(f"/v1/items/{i}")
    assert (r.status_code, r.json()["error"]["code"]) == (404, "not_found")
    assert not _artifact(data_root, body).exists()
    assert client.get("/v1/items").json()["items"] == []
    r = client.delete(f"/v1/items/{i}")
    assert (r.status_code, r.json()["error"]["code"]) == (404, "not_found")


def test_retract_of_a_locked_item(client: TestClient) -> None:
    i = client.post("/v1/captures", data={"text": "x", "locked": "true"}).json()["id"]
    assert client.delete(f"/v1/items/{i}").status_code == 204
    assert client.get(f"/v1/items/{i}").status_code == 404


def test_con_1_6_every_access_is_audited(
    client: TestClient, audit_rows: Callable[[], list[dict[str, Any]]]
) -> None:
    i = client.post("/v1/captures", data={"text": "x"}).json()["id"]
    client.get(f"/v1/items/{i}")
    client.get("/v1/items")
    client.delete(f"/v1/items/{i}")
    assert [r["op"] for r in audit_rows() if r["op"] != "session.start"] == [
        "capture.create",
        "item.read",
        "item.list",
        "item.retract",
    ]
    assert all(r["actor"] == "owner" and r["purpose"] for r in audit_rows())


def test_original_read_is_audited_with_its_digest(
    client: TestClient, audit_rows: Callable[[], list[dict[str, Any]]]
) -> None:
    body = b"photo"
    i = client.post("/v1/captures", files={"file": ("p.jpg", body, "image/jpeg")}).json()["id"]
    client.get(f"/v1/items/{i}/original")
    last = audit_rows()[-1]
    assert (last["op"], last["purpose"], last["item_id"]) == ("original.read", "view", i)
    assert last["digest"] == hashlib.sha256(body).hexdigest()


def test_audit_holds_no_content(client: TestClient, data_root: Path) -> None:
    assert client.post("/v1/captures", data={"text": "zebra-quartz-7"}).status_code == 201
    files = [p for p in (data_root / "audit").rglob("*") if p.is_file()]
    assert files
    assert all(b"zebra-quartz-7" not in p.read_bytes() for p in files)


def test_list_is_newest_first_across_both_stores_and_pages(client: TestClient) -> None:
    ids = [
        client.post("/v1/captures", data={"text": f"n{n}", "locked": str(n % 2 == 0)}).json()["id"]
        for n in range(3)
    ]
    page = client.get("/v1/items?limit=2").json()
    assert [i["id"] for i in page["items"]] == [ids[2], ids[1]]
    assert page["next_before"] == ids[1]
    assert all("text" not in i for i in page["items"])
    rest = client.get(f"/v1/items?limit=2&before={page['next_before']}").json()
    assert rest == {"items": [client.get("/v1/items").json()["items"][2]], "next_before": None}
    for bad in ("limit=0", "limit=101", "limit=many"):
        r = client.get(f"/v1/items?{bad}")
        assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_request"


def test_unknown_item_is_not_found(client: TestClient) -> None:
    for path in ("/v1/items/nope", "/v1/items/nope/original"):
        r = client.get(path)
        assert (r.status_code, r.json()["error"]["code"]) == (404, "not_found")


def test_fr_15_8_empty_installation_is_valid(client: TestClient) -> None:
    assert client.get("/v1/items").json() == {"items": [], "next_before": None}
    assert client.get("/v1/status").status_code == 200


def test_status_reports_services_and_backups(client: TestClient) -> None:
    s = client.get("/v1/status").json()
    assert [r["service"] for r in s["services"]] == ["api", "worker", "connector-gmail", "backup"]
    assert s["services"][0]["state"] == "running"  # the api beats at start
    assert s["services"][1]["state"] == "never started"
    assert s["last_backup"] is None and s["last_restore_drill"] is None


def test_runs_on_a_day(client: TestClient) -> None:
    assert client.get("/v1/runs?day=2027-01-01").json() == {"runs": []}
    r = client.get("/v1/runs?day=yesterday")
    assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_request")


def test_originals_are_served_inert(client: TestClient) -> None:
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>fetch("/v1/items")</script></svg>'
    i = client.post("/v1/captures", files={"file": ("x.svg", svg, "image/svg+xml")}).json()["id"]
    r = client.get(f"/v1/items/{i}/original")
    assert r.status_code == 200 and r.content == svg
    assert r.headers["x-content-type-options"] == "nosniff"
    csp = r.headers["content-security-policy"]
    assert "sandbox" in csp and "default-src 'none'" in csp and "script-src" not in csp
    assert r.headers["content-disposition"].startswith("attachment")
    for name, body, mt in (("p.jpg", b"jpeg", "image/jpeg"), ("v.m4a", b"m4a", "audio/mp4")):
        j = client.post("/v1/captures", files={"file": (name, body, mt)}).json()["id"]
        o = client.get(f"/v1/items/{j}/original")
        assert o.headers["content-disposition"] == "inline"
        assert o.headers["x-content-type-options"] == "nosniff"
        assert o.headers["content-security-policy"] == csp
