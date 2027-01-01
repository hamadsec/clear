from collections.abc import Callable
from typing import Any

from fastapi.testclient import TestClient


def test_con_3_8_everything_needs_a_session(anon: TestClient) -> None:
    for method, path in (
        ("POST", "/v1/captures"),
        ("GET", "/v1/items"),
        ("GET", "/v1/items/x"),
        ("GET", "/v1/items/x/original"),
        ("DELETE", "/v1/items/x"),
        ("GET", "/v1/status"),
        ("GET", "/v1/runs?day=2027-01-01"),
    ):
        assert anon.request(method, path).json()["error"]["code"] == "not_signed_in"
    for method in ("GET", "DELETE"):
        r = anon.request(method, "/v1/session")
        assert (r.status_code, r.json()["error"]["code"]) == (401, "not_signed_in")


def test_health_and_meta_need_no_session(anon: TestClient) -> None:
    assert anon.get("/v1/health").json() == {"ok": True}
    assert anon.get("/v1/meta").json() == {
        "contract": "1.0",
        "engine": "0.4.8",
        "timezone": "UTC",
    }


def test_not_set_up_is_said_plainly(fresh_anon: TestClient) -> None:
    r = fresh_anon.post("/v1/session", json={"passphrase": "anything at all"})
    assert (r.status_code, r.json()["error"]["code"]) == (503, "not_set_up")
    assert "docker compose exec api python -m clear set-passphrase" in r.json()["error"]["message"]


def test_cookie_flags(anon: TestClient, passphrase: str) -> None:
    r = anon.post("/v1/session", json={"passphrase": passphrase})
    assert r.status_code == 204
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("clear_session=")
    for flag in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/", "Max-Age=2592000"):
        assert flag in cookie.split("; "), (flag, cookie)


def test_session_is_described_and_ends(
    client: TestClient, audit_rows: Callable[[], list[dict[str, Any]]]
) -> None:
    s = client.get("/v1/session").json()
    assert s["actor"] == "owner" and s["expires_at"].endswith("Z")
    assert client.delete("/v1/session").status_code == 204
    r = client.get("/v1/items")
    assert (r.status_code, r.json()["error"]["code"]) == (401, "not_signed_in")
    assert [(r["op"], r["purpose"]) for r in audit_rows()] == [
        ("session.start", "sign-in"),
        ("session.end", "sign-in"),
    ]


def test_wrong_passphrase_then_too_many_attempts(
    anon: TestClient, passphrase: str, audit_rows: Callable[[], list[dict[str, Any]]]
) -> None:
    for _ in range(5):
        r = anon.post("/v1/session", json={"passphrase": "not the passphrase"})
        assert (r.status_code, r.json()["error"]["code"]) == (401, "wrong_passphrase")
    r = anon.post("/v1/session", json={"passphrase": passphrase})
    assert (r.status_code, r.json()["error"]["code"]) == (429, "too_many_attempts")
    assert 0 < int(r.headers["retry-after"]) <= 15 * 60
    assert [r["op"] for r in audit_rows()] == ["session.fail"] * 5
    assert "set-cookie" not in r.headers


def test_cross_site_post_is_refused(client: TestClient) -> None:
    r = client.post("/v1/captures", data={"text": "x"}, headers={"Origin": "https://evil.example"})
    assert (r.status_code, r.json()["error"]["code"]) == (403, "cross_site_request")
    i = client.post("/v1/captures", data={"text": "x"}).json()["id"]
    r = client.delete(f"/v1/items/{i}", headers={"Origin": "https://evil.example"})
    assert (r.status_code, r.json()["error"]["code"]) == (403, "cross_site_request")
    assert len(client.get("/v1/items").json()["items"]) == 1
    same = client.post("/v1/captures", data={"text": "y"}, headers={"Origin": "https://testserver"})
    assert same.status_code == 201


def test_oversized_sign_in_body_is_refused(anon: TestClient) -> None:
    r = anon.post("/v1/session", json={"passphrase": "x" * 8192})
    assert (r.status_code, r.json()["error"]["code"]) == (413, "too_large")
    r = anon.post(
        "/v1/session",
        content=iter([b'{"passphrase": "', b"x" * 8192, b'"}']),
        headers={"content-type": "application/json"},
    )
    assert (r.status_code, r.json()["error"]["code"]) == (413, "too_large")
