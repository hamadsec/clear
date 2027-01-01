"""Who may open which data: Architecture 6.2's table, read from `docker compose config`.

No container runs here.
"""

ENGINE = ("api", "worker", "connector-gmail", "backup")
FIVE = ("web", *ENGINE)

EXPECTED = {  # service -> {volume: "rw" | "ro"}
    "web": {},
    # The index read-write for the same reason as backup below; the api opens it read-only
    # (engine test test_api_never_opens_the_index_writable, Phase 4 Task 2).
    "api": {"holdings": "rw", "locked": "rw", "audit": "rw", "ops": "rw", "index": "rw"},
    "worker": {"holdings": "rw", "index": "rw", "inbox": "rw", "audit": "rw", "ops": "rw"},
    "connector-gmail": {"inbox": "rw", "ops": "rw", "connector-secrets": "rw"},
    # Read-write: SQLite cannot open a WAL database through a read-only mount (Task 12's
    # readonly_wal tests). That the backup only reads them rests on the engine test
    # test_backup_code_never_opens_a_writable_connection (Architecture 6.2).
    "backup": {
        "holdings": "rw",
        "locked": "rw",
        "audit": "rw",
        "ops": "rw",
        "backup-scratch": "rw",
    },
    # Run by hand for one import; the source folder is given with -v on each run, never here.
    "import": {"holdings": "rw", "audit": "rw", "ops": "rw"},
}

# Twice the peak measured under load (docs/measurements.md, Task 13; the worker's reading in
# Phase 3 Task 11).
MEMORY = {"web": "64m", "api": "224m", "worker": "256m", "connector-gmail": "64m", "backup": "64m"}


def _bytes(limit: str | int) -> int:
    text = str(limit).strip().lower().removesuffix("b")
    units = {"k": 1024, "m": 1024**2, "g": 1024**3}
    if text and text[-1] in units:
        return int(text[:-1]) * units[text[-1]]
    return int(text)


def named_volumes(cfg: dict, service: str) -> dict[str, str]:
    return {
        v["source"]: "ro" if v.get("read_only") else "rw"
        for v in cfg["services"][service].get("volumes", [])
        if v["type"] == "volume"
    }


def binds(cfg: dict, service: str) -> dict[str, bool]:
    """Bind-mount target -> read-only?"""
    return {
        v["target"]: bool(v.get("read_only"))
        for v in cfg["services"][service].get("volumes", [])
        if v["type"] == "bind"
    }


def test_arch_6_2_mount_table_is_exactly_the_design(cfg: dict) -> None:
    assert {s: named_volumes(cfg, s) for s in EXPECTED} == EXPECTED


def test_the_five_services_restore_and_import_are_all_there_is(cfg: dict) -> None:
    assert set(cfg["services"]) == {*FIVE, "restore", "import"}


def secrets(cfg: dict, service: str) -> set[str]:
    return {
        s if isinstance(s, str) else s["source"] for s in cfg["services"][service].get("secrets", [])
    }


KEYS = {"openrouter_key", "openrouter_key_2"}
PUSH_KEY = "push_key"  # the VAPID key that signs the daily reminder (Phase 5 Task 5)


def test_only_backup_restore_and_worker_hold_a_secret(cfg: dict) -> None:
    assert {s for s in cfg["services"] if secrets(cfg, s)} == {"backup", "restore", "worker"}
    assert secrets(cfg, "backup") == secrets(cfg, "restore") == {"backup_identity"}


def test_worker_alone_holds_the_keys(cfg: dict) -> None:
    holders = {s for s in cfg["services"] if secrets(cfg, s) & KEYS}
    assert holders == {"worker"}
    assert secrets(cfg, "worker") == {*KEYS, PUSH_KEY}  # and not the backup key
    assert set(cfg["secrets"]) == {"backup_identity", PUSH_KEY, *KEYS}
    for key in KEYS:
        assert cfg["secrets"][key].get("file"), key  # a file on the host, never an inline value
        assert "environment" not in cfg["secrets"][key], key


def test_push_key_only_in_the_worker(cfg: dict) -> None:
    """The api learns the public key from ops.db; only the worker, which sends, holds the key."""
    assert {s for s in cfg["services"] if PUSH_KEY in secrets(cfg, s)} == {"worker"}
    push = cfg["secrets"][PUSH_KEY]
    assert push.get("file", "").endswith("push_key.pem")  # a file on the host, never inline
    assert "environment" not in push


def test_api_index_mount_is_rw_and_worker_alone_holds_keys(cfg: dict) -> None:
    """Phase 4: the api's index mount is read-write (SQLite cannot open a cleanly closed WAL
    database through a read-only mount); read-only is kept by code. Keys stay in the worker."""
    assert named_volumes(cfg, "api")["index"] == "rw"
    assert named_volumes(cfg, "worker")["index"] == "rw"
    assert {s for s in cfg["services"] if "index" in named_volumes(cfg, s)} == {"api", "worker"}
    assert not secrets(cfg, "api")
    assert {s for s in cfg["services"] if secrets(cfg, s) & KEYS} == {"worker"}


def test_worker_has_no_locked_store_and_no_inner_network(cfg: dict) -> None:
    worker = cfg["services"]["worker"]
    assert "locked" not in named_volumes(cfg, "worker")
    assert not any("/data/locked" in str(v.get("target")) for v in worker.get("volumes", []))
    assert worker.get("network_mode") is None
    # egress to OpenRouter, and askline to the api alone (Phase 4 Task 3).
    assert set(worker["networks"]) == {"egress", "askline"}
    assert "inner" not in worker["networks"]
    # Not internal: the worker reaches OpenRouter. No port, and nothing else joins it.
    assert not cfg["networks"]["egress"].get("internal")
    others = {s for s, svc in cfg["services"].items() if "egress" in svc.get("networks", {})}
    assert others == {"worker"}
    assert not worker.get("ports")


def test_only_web_publishes_a_port_and_only_on_loopback(cfg: dict) -> None:
    published = {s: cfg["services"][s].get("ports", []) for s in cfg["services"]}
    assert {s for s, p in published.items() if p} == {"web"}
    (port,) = published["web"]
    assert port["host_ip"] == "127.0.0.1"
    assert port["target"] == 8080


def test_api_has_no_route_to_the_internet(cfg: dict) -> None:
    api = cfg["services"]["api"]
    assert set(api["networks"]) == {"inner", "askline"}
    assert cfg["networks"]["inner"].get("internal") is True
    assert cfg["networks"]["askline"].get("internal") is True
    assert set(cfg["services"]["web"]["networks"]) == {"edge", "inner"}


def test_connector_backup_restore_import_have_no_network(cfg: dict) -> None:
    for s in ("connector-gmail", "backup", "restore", "import"):
        assert cfg["services"][s].get("network_mode") == "none", s
        assert not cfg["services"][s].get("networks"), s


def test_every_service_is_hardened_and_limited(cfg: dict) -> None:
    for name, svc in cfg["services"].items():
        assert svc.get("read_only") is True, name
        assert "/tmp" in {t.split(":")[0] for t in svc.get("tmpfs", [])}, name  # noqa: S108
        assert svc.get("cap_drop") == ["ALL"], name
        assert "no-new-privileges:true" in svc.get("security_opt", []), name
        assert str(svc.get("user", "")).split(":")[0] == "10001", name
        assert svc.get("mem_limit"), name
    for name, limit in MEMORY.items():
        svc = cfg["services"][name]
        assert _bytes(svc["mem_limit"]) == _bytes(limit), name
        assert svc.get("restart") == "unless-stopped", name
    assert {"/data", "/config"} <= {t.split(":")[0] for t in cfg["services"]["web"]["tmpfs"]}


def test_engine_services_read_clear_toml_read_only(cfg: dict) -> None:
    for s in (*ENGINE, "restore", "import"):
        assert binds(cfg, s).get("/etc/clear/clear.toml") is True, s
    assert "/etc/clear/clear.toml" not in binds(cfg, "web")


def test_only_backup_and_restore_see_the_backup_folder(cfg: dict) -> None:
    holders = {s for s in cfg["services"] if "/backup" in binds(cfg, s)}
    assert holders == {"backup", "restore"}
    assert binds(cfg, "restore")["/backup"] is True  # restore only reads the backups


def test_restore_runs_only_by_hand_with_all_four_data_volumes(cfg: dict) -> None:
    restore = cfg["services"]["restore"]
    assert restore.get("profiles") == ["restore"]
    assert named_volumes(cfg, "restore") == {
        "holdings": "rw",
        "locked": "rw",
        "audit": "rw",
        "ops": "rw",
    }


def test_engine_services_wait_for_a_healthy_api(cfg: dict) -> None:
    assert cfg["services"]["api"]["healthcheck"]["test"]
    for s in ("worker", "connector-gmail", "backup"):
        assert cfg["services"][s]["depends_on"]["api"]["condition"] == "service_healthy", s


def test_import_runs_only_by_hand_and_sees_no_source_of_its_own(cfg: dict) -> None:
    imp = cfg["services"]["import"]
    assert imp.get("profiles") == ["import"]
    assert imp["entrypoint"] == ["python", "-m", "clear", "import"]
    assert imp.get("restart") == "no"
    assert _bytes(imp["mem_limit"]) == _bytes("64m")  # twice the Task 8 peak, rounded up
    assert imp["depends_on"]["api"]["condition"] == "service_healthy"
    assert imp.get("stop_grace_period") == "30s"  # time to revert on SIGTERM (pre-flight F15)
    assert not imp.get("secrets")
    env = imp["environment"]
    assert env["PYTHONDONTWRITEBYTECODE"] == env["PYTHONUNBUFFERED"] == "1"
    assert env["CLEAR_IMPORT_REPORTS_SHOWN"] == "./import-reports"  # the default, as given
    # The owner's folder is given with -v "<folder>:/source:ro" on each run (decision D2).
    assert set(binds(cfg, "import")) == {"/etc/clear/clear.toml", "/reports"}
    reports = next(v for v in imp["volumes"] if v["target"] == "/reports")
    assert not reports.get("read_only")
    # A fresh install has no import-reports folder yet (pre-flight F26). Compose 5 leaves the
    # key out of `config` when it is true, its default; it prints it only when false.
    assert reports.get("bind", {}).get("create_host_path", True) is True


def test_only_api_and_worker_join_askline(cfg: dict) -> None:
    """The one channel between api and worker (Architecture 6.2, Phase 4 Task 3): an internal
    network of its own, joined by those two alone; the worker publishes no port on it."""
    assert cfg["networks"]["askline"].get("internal") is True
    members = {s for s, svc in cfg["services"].items() if "askline" in svc.get("networks", {})}
    assert members == {"api", "worker"}
    assert not cfg["services"]["worker"].get("ports")
    assert "inner" not in cfg["services"]["worker"]["networks"]
    assert "egress" not in cfg["services"]["api"]["networks"]
