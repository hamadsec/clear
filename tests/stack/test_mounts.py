"""Who may open which data: Architecture 6.2's table, read from `docker compose config`.

No container runs here.
"""

ENGINE = ("api", "worker", "connector-gmail", "backup")
FIVE = ("web", *ENGINE)

EXPECTED = {  # service -> {volume: "rw" | "ro"}
    "web": {},
    "api": {"holdings": "rw", "locked": "rw", "audit": "rw", "ops": "rw", "index": "ro"},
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
}

# Twice the peak measured under load (docs/measurements.md, Task 13).
MEMORY = {"web": "64m", "api": "224m", "worker": "64m", "connector-gmail": "64m", "backup": "64m"}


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


def test_the_five_services_and_restore_are_all_there_is(cfg: dict) -> None:
    assert set(cfg["services"]) == {*FIVE, "restore"}


def test_only_backup_holds_a_secret(cfg: dict) -> None:
    assert {s for s in cfg["services"] if cfg["services"][s].get("secrets")} == {
        "backup",
        "restore",
    }


def test_only_web_publishes_a_port_and_only_on_loopback(cfg: dict) -> None:
    published = {s: cfg["services"][s].get("ports", []) for s in cfg["services"]}
    assert {s for s, p in published.items() if p} == {"web"}
    (port,) = published["web"]
    assert port["host_ip"] == "127.0.0.1"
    assert port["target"] == 8080


def test_api_has_no_route_to_the_internet(cfg: dict) -> None:
    api = cfg["services"]["api"]
    assert set(api["networks"]) == {"inner"}
    assert cfg["networks"]["inner"].get("internal") is True
    assert set(cfg["services"]["web"]["networks"]) == {"edge", "inner"}


def test_worker_connector_backup_have_no_network(cfg: dict) -> None:
    for s in ("worker", "connector-gmail", "backup", "restore"):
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
    for s in (*ENGINE, "restore"):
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
