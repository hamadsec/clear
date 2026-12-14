"""Contract v1 import routes: list, read with report, undo; status flags an interrupted one."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from clear.config import Config
from clear.db import open_db
from clear.imports.batch import ImportOptions
from clear.imports.run import run_import
from clear.stores import Store, db_path
from tests.unit.import_helpers import ALL, fake_mounts, make, make_corpus

AuditRows = Callable[[], list[dict[str, Any]]]


def _import(cfg: Config, source: Path, name: str, tmp_path: Path) -> str:
    mounts = fake_mounts(tmp_path / f"proc-{name}", source)
    reports = tmp_path / f"reports-{name}"
    reports.mkdir()
    opts = ImportOptions(name=name, layer="external", source=source, only=ALL)
    s = run_import(cfg, opts, reports_dir=reports, mounts_file=mounts)
    assert s.status == "complete", s
    return s.batch_id


def _set(cfg: Config, batch_id: str, status: str, beat_at: str | None = None) -> None:
    conn = open_db(db_path(cfg, Store.HOLDINGS))
    try:
        conn.execute(
            "UPDATE import_batch SET status = ?, beat_at = coalesce(?, beat_at) WHERE id = ?",
            (status, beat_at, batch_id),
        )
    finally:
        conn.close()


@pytest.fixture
def imported_batch(client: TestClient, cfg: Config, tmp_path: Path) -> str:
    src = make_corpus(tmp_path / "source")
    make(src / "page.html", b"<script>alert(1)</script>")
    make(src / "blob.unknownext", b"\x00\x01 made-up bytes")
    return _import(cfg, src, "made-up batch", tmp_path)


@pytest.fixture
def running_batch(imported_batch: str, cfg: Config) -> str:
    _set(cfg, imported_batch, "running", "2099-01-01T00:00:00.000000Z")
    return imported_batch


@pytest.fixture
def stale_batch(imported_batch: str, cfg: Config) -> str:
    _set(cfg, imported_batch, "running", "2020-01-01T00:00:00.000000Z")
    return imported_batch


def test_fr_14_8_revert_through_the_contract(client: TestClient, imported_batch: str) -> None:
    r = client.delete(f"/v1/imports/{imported_batch}")
    assert r.status_code == 200 and r.json()["items_removed"] > 0
    assert r.json()["artifacts_removed"] > 0
    got = client.get(f"/v1/imports/{imported_batch}").json()
    assert got["state"] == "reverted" and got["report"] is None
    assert client.get("/v1/items").json()["items"] == []


def test_fr_14_10_report_through_the_contract(client: TestClient, imported_batch: str) -> None:
    got = client.get(f"/v1/imports/{imported_batch}")
    assert got.status_code == 200
    body = got.json()
    assert "Every file is accounted for" in body["report"]
    assert body["id"] == imported_batch and body["state"] == "complete"
    assert body["layer"] == "external" and body["found"] == body["imported"] + body["skipped"]
    listed = client.get("/v1/imports").json()["imports"]
    assert [i["id"] for i in listed] == [imported_batch]
    assert "report" not in listed[0]


def test_list_is_newest_first(client: TestClient, cfg: Config, tmp_path: Path) -> None:
    a = _import(cfg, make_corpus(tmp_path / "one"), "first", tmp_path)
    other = tmp_path / "two"
    make(other / "x.txt", b"made-up other text")
    b = _import(cfg, other, "second", tmp_path)
    assert [i["id"] for i in client.get("/v1/imports").json()["imports"]] == [b, a]


def test_unknown_import_is_not_found(client: TestClient) -> None:
    for call in (client.get, client.delete):
        r = call("/v1/imports/00000000-0000-7000-8000-000000000000")
        assert (r.status_code, r.json()["error"]["code"]) == (404, "not_found")


def test_running_import_cannot_be_reverted(client: TestClient, running_batch: str) -> None:
    r = client.delete(f"/v1/imports/{running_batch}")
    assert r.status_code == 409 and r.json()["error"]["code"] == "import_running"
    assert r.json()["error"]["message"] == "This import is still running; wait for it to finish."
    assert client.get(f"/v1/imports/{running_batch}").json()["state"] == "running"


def test_a_second_revert_while_one_runs_is_refused(
    client: TestClient, imported_batch: str, cfg: Config
) -> None:
    _set(cfg, imported_batch, "reverting", "2099-01-01T00:00:00.000000Z")
    r = client.delete(f"/v1/imports/{imported_batch}")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "import_running")
    assert r.json()["error"]["message"] == (
        "This import is being undone right now; wait for that to finish."
    )


def test_revert_refused_names_the_import_to_undo_first(
    client: TestClient, cfg: Config, tmp_path: Path
) -> None:
    first = _import(cfg, make_corpus(tmp_path / "one"), "first", tmp_path)
    later = tmp_path / "two"
    make(later / "again.csv", b"a,b\n1,2\n")  # the same bytes as one.csv of the first batch
    _import(cfg, later, "second", tmp_path)
    r = client.delete(f"/v1/imports/{first}")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "revert_refused")
    assert "second" in r.json()["error"]["message"]


def test_interrupted_import_shows_in_status(client: TestClient, stale_batch: str) -> None:
    assert client.get("/v1/status").json()["interrupted_import"] == stale_batch
    assert client.get(f"/v1/imports/{stale_batch}").json()["state"] == "interrupted"
    assert client.delete(f"/v1/imports/{stale_batch}").status_code == 200
    assert client.get("/v1/status").json()["interrupted_import"] is None


def test_status_has_no_interrupted_import_normally(client: TestClient, imported_batch: str) -> None:
    assert client.get("/v1/status").json()["interrupted_import"] is None


def test_pending_items_absent_from_items_list(client: TestClient, running_batch: str) -> None:
    assert client.get("/v1/items").json()["items"] == []


def _item_with(client: TestClient, media_type: str) -> str:
    items = client.get("/v1/items").json()["items"]
    found: str = next(i["id"] for i in items if i["media_type"].startswith(media_type))
    return found


def test_document_item_original_is_served_as_a_download(
    client: TestClient, imported_batch: str
) -> None:
    r = client.get(f"/v1/items/{_item_with(client, 'application/pdf')}/original")
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"] == "attachment"
    assert r.content == b"%PDF-1.4 made-up"


@pytest.mark.parametrize(
    ("media", "data"),
    [("text/html", b"<script>alert(1)</script>"), ("application/octet-stream", b"\x00\x01")],
)
def test_d4_html_and_unknown_files_are_never_served_inline(
    client: TestClient, imported_batch: str, media: str, data: bytes
) -> None:
    r = client.get(f"/v1/items/{_item_with(client, media)}/original")
    assert r.status_code == 200
    assert r.headers["content-disposition"] == "attachment"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]
    assert r.content.startswith(data)


def test_con_3_8_import_routes_need_a_session(anon: TestClient) -> None:
    some = "/v1/imports/00000000-0000-7000-8000-000000000000"
    assert anon.get("/v1/imports").status_code == 401
    assert anon.get(some).status_code == 401
    assert anon.delete(some).status_code == 401


def test_import_routes_are_audited(
    client: TestClient, imported_batch: str, audit_rows: AuditRows
) -> None:
    client.get("/v1/imports")
    client.get(f"/v1/imports/{imported_batch}")
    client.delete(f"/v1/imports/{imported_batch}")
    rows = audit_rows()
    by_op = {r["op"]: r for r in rows}
    assert by_op["import.list"]["purpose"] == "view" and by_op["import.list"]["actor"] == "owner"
    assert by_op["import.read"]["purpose"] == "view"
    assert by_op["import.revert"]["purpose"] == f"import-revert:{imported_batch}"
    assert by_op["import.revert"]["actor"] == "owner"


def test_no_route_starts_an_import(client: TestClient) -> None:
    assert client.post("/v1/imports", json={}).status_code == 405


def test_capture_still_works_after_a_revert(client: TestClient, imported_batch: str) -> None:
    client.delete(f"/v1/imports/{imported_batch}")
    assert client.post("/v1/captures", data={"text": "a phone capture"}).status_code == 201
