from pathlib import Path

import pytest

from clear.config import MAX_UPLOAD_MB_CEILING, Config, ConfigError, load_config
from clear.stores import Store, artifact_root, db_path


def write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "c.toml"
    p.write_text(text)
    return p


def test_fr_15_2_missing_file_gives_defaults(tmp_path: Path) -> None:
    assert load_config(tmp_path / "none.toml") == Config()


def test_values_are_read(tmp_path: Path) -> None:
    p = write(
        tmp_path,
        '[install]\ntimezone = "Europe/Helsinki"\n[capture]\nmax_upload_mb = 5\n'
        "[session]\ndays = 7\n[worker]\ncycle_seconds = 10\n"
        '[backup]\ntime = "04:30"\nkeep_nights = 3\ndrill_weekday = "friday"\n',
    )
    cfg = load_config(p)
    assert (cfg.timezone, cfg.max_upload_mb, cfg.session_days, cfg.cycle_seconds) == (
        "Europe/Helsinki",
        5,
        7,
        10,
    )
    assert (cfg.backup_time, cfg.backup_keep_nights, cfg.drill_weekday) == ("04:30", 3, "friday")


def test_unknown_key_is_named(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="max_uplod_mb"):
        load_config(write(tmp_path, "[capture]\nmax_uplod_mb = 5\n"))


def test_unknown_section_is_named(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="bogus"):
        load_config(write(tmp_path, "[bogus]\nx = 1\n"))


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ('[capture]\nmax_upload_mb = "5"\n', "max_upload_mb"),
        ("[capture]\nmax_upload_mb = true\n", "max_upload_mb"),
        ("[capture]\nmax_upload_mb = 0\n", "max_upload_mb"),
        ("[session]\ndays = -1\n", "days"),
        ("[worker]\ncycle_seconds = 0\n", "cycle_seconds"),
        ("[backup]\nkeep_nights = 0\n", "keep_nights"),
        ('[install]\ntimezone = "Not/AZone"\n', "timezone"),
        ('[backup]\ntime = "25:00"\n', "time"),
        ('[backup]\ntime = "3am"\n', "time"),
        ('[backup]\ndrill_weekday = "Sunday"\n', "drill_weekday"),
        ('[backup]\ndrill_weekday = "funday"\n', "drill_weekday"),
    ],
)
def test_bad_values_name_the_key(tmp_path: Path, text: str, key: str) -> None:
    with pytest.raises(ConfigError, match=key):
        load_config(write(tmp_path, text))


def test_max_upload_mb_must_fit_under_the_web_front_limit(tmp_path: Path) -> None:
    ok = load_config(write(tmp_path, f"[capture]\nmax_upload_mb = {MAX_UPLOAD_MB_CEILING}\n"))
    assert ok.max_upload_mb == MAX_UPLOAD_MB_CEILING == 60
    with pytest.raises(ConfigError, match=r"\[capture\] max_upload_mb can be at most 60"):
        load_config(write(tmp_path, "[capture]\nmax_upload_mb = 61\n"))


def test_broken_toml_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, "[capture\n"))


def test_example_file_loads_as_defaults() -> None:
    example = Path(__file__).resolve().parents[3] / "clear.example.toml"
    if example.exists():  # not copied into the dev image's build context in every layout
        assert load_config(example) == Config()


def test_paths(tmp_path: Path) -> None:
    cfg = Config(data_root=tmp_path)
    assert db_path(cfg, Store.OPS) == tmp_path / "ops" / "ops.db"
    assert db_path(cfg, Store.HOLDINGS) == tmp_path / "holdings" / "holdings.db"
    assert artifact_root(cfg, Store.HOLDINGS) == tmp_path / "holdings" / "artifacts"
    assert artifact_root(cfg, Store.LOCKED) == tmp_path / "locked" / "artifacts-locked"


def test_config_reads_import_settings(tmp_path: Path) -> None:
    assert Config().import_date_keys == ("date", "created")
    cfg = load_config(
        write(
            tmp_path,
            '[import]\nmax_file_mb = 5\ndate_keys = ["published"]\nsample_size = 7\n',
        )
    )
    assert (cfg.import_max_file_mb, cfg.import_date_keys, cfg.import_sample_size) == (
        5,
        ("published",),
        7,
    )


@pytest.mark.parametrize(
    "text",
    [
        '[import]\ndate_keys = "date"\n',
        "[import]\ndate_keys = []\n",
        "[import]\ndate_keys = [1]\n",
    ],
)
def test_import_date_keys_must_be_a_list_of_names(tmp_path: Path, text: str) -> None:
    with pytest.raises(ConfigError, match=r"\[import\] date_keys"):
        load_config(write(tmp_path, text))


def test_interpret_base_url_defaults_to_openrouter(tmp_path: Path) -> None:
    assert Config().interpret_base_url == "https://openrouter.ai/api/v1"
    assert load_config(tmp_path / "none.toml").interpret_base_url == "https://openrouter.ai/api/v1"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://openrouter.ai/api/v1/", "https://openrouter.ai/api/v1"),
        ("http://openrouter-stub:8080/api/v1", "http://openrouter-stub:8080/api/v1"),
    ],
)
def test_interpret_base_url_takes_https_or_a_compose_service(
    tmp_path: Path, value: str, expected: str
) -> None:
    cfg = load_config(write(tmp_path, f'[interpret]\nbase_url = "{value}"\n'))
    assert cfg.interpret_base_url == expected


@pytest.mark.parametrize(
    "value",
    [
        "http://example.invalid/api/v1",  # plain http off the Compose network: the key in clear
        "http://127.0.0.1:8080/api/v1",
        "http://[::1]:8080/api/v1",
        # Dotless numeric hosts the resolver reads as IPv4 addresses (pre-flight F28 review M1).
        "http://134744072/api/v1",
        "http://0x7f000001/api/v1",
        "http://017700000001/api/v1",
        "http://0x08.0x08.0x08.0x08/api/v1",
        "http://[::ffff:808:808]/api/v1",
        # A dotless name that is not the stub can still resolve outside Compose (search domains).
        "http://localhost:8080/api/v1",
        "http://evil:8080/api/v1",
        "ftp://openrouter.ai/api/v1",
        "https:///api/v1",
        "https://user:pw@openrouter.ai/api/v1",
        "https://openrouter.ai/api/v1?x=1",
        "openrouter.ai/api/v1",
        "",
    ],
)
def test_pre_flight_f28_base_url_cannot_send_the_key_anywhere(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError, match=r"\[interpret\] base_url"):
        load_config(write(tmp_path, f'[interpret]\nbase_url = "{value}"\n'))


def test_push_contact_and_the_test_host(tmp_path: Path) -> None:
    """Phase 5 Task 5: the VAPID contact, and the stub host allowed only when asked for."""
    assert Config().push_contact == "https://github.com/hamadsec/clear"
    assert Config().push_plain_http_hosts == frozenset()
    cfg = load_config(
        write(
            tmp_path, '[push]\ncontact = "mailto:owner@example.invalid"\nallow_test_host = true\n'
        )
    )
    assert cfg.push_contact == "mailto:owner@example.invalid"
    assert cfg.push_plain_http_hosts == frozenset({"push-stub"})


@pytest.mark.parametrize(
    "text",
    [
        '[push]\ncontact = "owner@example.invalid"\n',
        '[push]\ncontact = "http://example.invalid"\n',
        '[push]\ncontact = "mailto:"\n',
        '[push]\ncontact = "https://example.invalid/a b"\n',
        '[push]\nallow_test_host = "yes"\n',
    ],
)
def test_bad_push_settings_are_refused(tmp_path: Path, text: str) -> None:
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, text))
