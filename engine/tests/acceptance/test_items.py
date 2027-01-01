import hashlib
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from clear.config import Config
from clear.imports.batch import ImportOptions
from clear.imports.run import run_import
from tests.acceptance.ask_bench import WorkerStub
from tests.unit.import_helpers import ALL, fake_mounts, make


def _artifact(data_root: Path, body: bytes) -> Path:
    d = hashlib.sha256(body).hexdigest()
    return data_root / "holdings" / "artifacts" / d[0:2] / d[2:4] / d


def test_con_6_3_damaged_artifact_is_reported_not_served(
    client: TestClient, data_root: Path
) -> None:
    # It ends in "!" on purpose: the damage once wrote "!" over the last byte, which left such a
    # file unchanged (about 1 run in 256). Flipping every bit of that byte always changes it.
    body = os.urandom(19_999) + b"!"
    i = client.post("/v1/captures", files={"file": ("p.jpg", body, "image/jpeg")}).json()["id"]
    path = _artifact(data_root, body)
    path.write_bytes(body[:-1] + bytes([body[-1] ^ 0xFF]))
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
    assert rest == {
        "items": [client.get("/v1/items").json()["items"][2]],
        "next_before": None,
        "hidden": None,
    }
    for bad in ("limit=0", "limit=101", "limit=many"):
        r = client.get(f"/v1/items?{bad}")
        assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_request"


def test_unknown_item_is_not_found(client: TestClient) -> None:
    for path in ("/v1/items/nope", "/v1/items/nope/original"):
        r = client.get(path)
        assert (r.status_code, r.json()["error"]["code"]) == (404, "not_found")


def test_fr_15_8_empty_installation_is_valid(client: TestClient) -> None:
    assert client.get("/v1/items").json() == {"items": [], "next_before": None, "hidden": None}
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


# --- the "My items" page (Phase 4 Task 4): kinds, titles, the hidden count. Made-up text only. ---


def _import_one(cfg: Config, tmp_path: Path, rel: str, data: bytes) -> str:
    src = tmp_path / "source"
    make(src / rel, data)
    mounts = fake_mounts(tmp_path / "proc", src)
    reports = tmp_path / "reports"
    reports.mkdir()
    opts = ImportOptions(name="made-up batch", layer="external", source=src, only=ALL)
    s = run_import(cfg, opts, reports_dir=reports, mounts_file=mounts)
    assert s.status == "complete", s
    return s.batch_id


def _photo(client: TestClient, n: int) -> str:
    body = b"made-up photo " + bytes([n])
    r = client.post("/v1/captures", files={"file": ("p.jpg", body, "image/jpeg")})
    return str(r.json()["id"])


def _listed(client: TestClient, **params: Any) -> dict[str, Any]:
    r = client.get("/v1/items", params=params)
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def test_items_filter_by_kind_and_report_hidden(
    client: TestClient, cfg: Config, tmp_path: Path
) -> None:
    notes = [
        client.post("/v1/captures", data={"text": f"made-up note {n}"}).json()["id"]
        for n in range(3)
    ]
    photos = [_photo(client, n) for n in range(2)]
    _import_one(cfg, tmp_path, "made-up.unknownext", b"\x00\x01 made-up bytes")
    page = _listed(client, kind="photo")
    assert [i["id"] for i in page["items"]] == photos[::-1]
    assert page["hidden"] == 4
    page = _listed(client, kind="note")
    assert sorted(i["id"] for i in page["items"]) == sorted(notes) and page["hidden"] == 3
    page = _listed(client, kind="imported")
    assert len(page["items"]) == 1 and page["hidden"] == 5
    (imported,) = page["items"]
    page = _listed(client, kind="document")
    assert [i["id"] for i in page["items"]] == [imported["id"]] and page["hidden"] == 5
    assert _listed(client, kind="voice") == {"items": [], "next_before": None, "hidden": 6}
    # Paging keeps the filter.
    first = _listed(client, kind="note", limit=2)
    assert len(first["items"]) == 2 and first["next_before"] is not None
    rest = _listed(client, kind="note", limit=2, before=first["next_before"])
    assert len(rest["items"]) == 1 and rest["next_before"] is None
    r = client.get("/v1/items", params={"kind": "bogus"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_request"


def test_item_titles_from_text_file_name_or_reading(
    client: TestClient, cfg: Config, tmp_path: Path, worker_stub: WorkerStub
) -> None:
    long = client.post("/v1/captures", data={"text": "\n  \n  " + "a" * 200 + "\nsecond"}).json()
    short = client.post("/v1/captures", data={"text": "  Made-up first line  \nnext"}).json()
    assert short["title"] == "Made-up first line"
    assert short["preview"] == "next"
    assert long["title"] == "a" * 79 + "…"
    photo = _photo(client, 9)
    doc = worker_stub.document("\nMade-up reading line one\nline two")
    _import_one(cfg, tmp_path, "folder/made-up letter.unknownext", b"\x00\x01 made-up")
    listed = {i["id"]: i for i in _listed(client)["items"]}
    titles = {k: v["title"] for k, v in listed.items()}
    assert titles[short["id"]] == "Made-up first line"
    assert titles[long["id"]] == "a" * 79 + "…"
    assert titles[doc] == "Made-up reading line one"
    assert listed[doc]["preview"] == "line two"
    assert titles[photo] == "Photo" and listed[photo]["preview"] is None
    assert "made up letter" in titles.values()
    one = client.get(f"/v1/items/{doc}").json()
    assert (one["title"], one["preview"]) == ("Made-up reading line one", "line two")


def test_fr_8_1_tidy_title_and_preview_leave_the_original_untouched(client: TestClient) -> None:
    text = "---\nauthor: made-up\n---\n# Made-up **Plan**\n\n- [ ] call [[Made-up Person]]\n"
    got = client.post("/v1/captures", data={"text": text}).json()
    assert (got["title"], got["preview"]) == ("Made-up Plan", "call Made-up Person")
    one = client.get(f"/v1/items/{got['id']}").json()
    assert one["text"] == text  # the original is untouched: the tidy layer is display only
    assert one["pictures"] == []


def test_fr_19_5_a_locked_item_is_tidied_from_its_own_store(client: TestClient) -> None:
    got = client.post(
        "/v1/captures", data={"text": "# Made-up _locked_ title\nsecret words", "locked": "true"}
    ).json()
    row = _listed(client)["items"][0]
    assert (row["id"], row["title"], row["preview"]) == (
        got["id"],
        "Made-up locked title",
        "secret words",
    )


def test_fr_20_3_a_note_names_the_pictures_clear_holds(
    client: TestClient, cfg: Config, tmp_path: Path
) -> None:
    src = tmp_path / "source"
    make(src / "made-up note.md", b"# Trip\n![[made-up view.jpg]] and ![[absent.png]]\n")
    make(src / "pics" / "made-up view.jpg", b"\xff\xd8\xff made-up jpeg bytes")
    make(src / "other.md", b"no pictures")
    mounts = fake_mounts(tmp_path / "proc", src)
    reports = tmp_path / "reports"
    reports.mkdir()
    opts = ImportOptions(name="made-up batch", layer="external", source=src, only=ALL)
    assert run_import(cfg, opts, reports_dir=reports, mounts_file=mounts).status == "complete"
    items = {i["title"]: i for i in _listed(client)["items"]}
    note = client.get(f"/v1/items/{items['Trip']['id']}").json()
    photo = next(i for i in items.values() if i["form"] == "image")
    assert note["pictures"] == [{"name": "made-up view.jpg", "item_id": photo["id"]}]


def test_locked_items_listed_with_their_layer(client: TestClient) -> None:
    locked = client.post(
        "/v1/captures", data={"text": "Made-up locked line\nmore", "locked": "true"}
    ).json()["id"]
    own = client.post("/v1/captures", data={"text": "made-up open note"}).json()["id"]
    page = _listed(client)
    assert [(i["id"], i["layer"]) for i in page["items"]] == [(own, "own"), (locked, "locked")]
    assert page["items"][1]["title"] == "Made-up locked line"
    assert page["hidden"] is None
    page = _listed(client, kind="note")
    assert [i["id"] for i in page["items"]] == [own, locked] and page["hidden"] == 0


def test_fr_20_12_no_item_hidden_for_lacking_the_attribute(
    client: TestClient, cfg: Config, tmp_path: Path
) -> None:
    made = [
        client.post("/v1/captures", data={"text": "made-up note"}).json()["id"],
        _photo(client, 1),  # no title, no reading
        client.post(
            "/v1/captures", files={"file": ("v.webm", b"made-up voice", "audio/webm")}
        ).json()["id"],
        client.post("/v1/captures", data={"text": "made-up secret", "locked": "true"}).json()["id"],
    ]
    _import_one(cfg, tmp_path, "made-up.unknownext", b"\x00\x01 made-up bytes")
    page = _listed(client)
    assert len(page["items"]) == 5 and set(made) <= {i["id"] for i in page["items"]}
    assert page["hidden"] is None
