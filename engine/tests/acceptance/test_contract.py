import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from clear.api.app import create_app
from clear.config import Config


def test_con_3_3_unknown_version_is_told_plainly(anon: TestClient) -> None:
    r = anon.get("/v2/items")
    assert r.status_code == 404
    assert (
        r.json()["error"]["code"] == "unsupported_contract_version"
        and "v1" in r.json()["error"]["message"]
    )


def test_unknown_path_under_v1_is_not_found(anon: TestClient) -> None:
    r = anon.get("/v1/nothing-here")
    assert (r.status_code, r.json()["error"]["code"]) == (404, "not_found")


def test_ir_8_published_contract_matches_the_code() -> None:
    assert json.loads(Path("engine/openapi.json").read_text()) == create_app(Config()).openapi()


@pytest.mark.config(timezone="Europe/Helsinki")
def test_meta_reports_the_configured_time_zone(client: TestClient) -> None:
    """M7: the page shows every date in the configured zone, so the api says which it is."""
    assert client.get("/v1/meta").json()["timezone"] == "Europe/Helsinki"
