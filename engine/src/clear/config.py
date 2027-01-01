"""Read clear.toml into a Config. A missing file gives the defaults."""

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# The web front (web/Caddyfile) refuses any request body over 64 MB (64,000,000 bytes). An upload
# of 60 MiB plus the form's own bytes still fits under that; a larger setting would let Caddy
# refuse with a bare 413 an upload the setting promised to accept.
MAX_UPLOAD_MB_CEILING = 60

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
# The one host the key may reach over plain http: the stack tests' stub, a Compose service on an
# internal network. Any other dotless name could be a numeric IPv4 form or resolve through a
# DNS search domain, so it is refused (Task 2 review M1).
PLAIN_HTTP_HOSTS = frozenset({"openrouter-stub"})

# The VAPID `sub` (RFC 8292): a contact for the push service, mailto: or https:. A self-hoster may
# put their own mailto: here.
PUSH_CONTACT = "https://github.com/hamadsec/clear"
# The one push host reached over plain http, and only with `[push] allow_test_host = true`: the
# stack tests' push stub, a Compose service on an internal network (tests/stack/push_stub.py).
PUSH_TEST_HOSTS = frozenset({"push-stub"})

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class ConfigError(Exception):
    """clear.toml is unreadable, has an unknown key, or has a bad value."""


@dataclass(frozen=True)
class Config:
    data_root: Path = Path("/data")
    timezone: str = "UTC"  # [install] timezone
    max_upload_mb: int = 50  # [capture] max_upload_mb
    session_days: int = 30  # [session] days
    cycle_seconds: int = 60  # [worker] cycle_seconds
    backup_time: str = "03:00"  # [backup] time, in `timezone`
    backup_keep_nights: int = 30  # [backup] keep_nights
    drill_weekday: str = "sunday"  # [backup] drill_weekday
    import_max_file_mb: int = 200  # [import] max_file_mb
    import_date_keys: tuple[str, ...] = ("date", "created")  # [import] date_keys
    import_sample_size: int = 100  # [import] sample_size
    interpret_base_url: str = OPENROUTER_BASE_URL  # [interpret] base_url, for tests
    push_contact: str = PUSH_CONTACT  # [push] contact
    push_allow_test_host: bool = False  # [push] allow_test_host, for the stack tests only
    # The worker's askline server (Phase 4 Task 3). Not a clear.toml setting: the address is
    # fixed by compose.yaml; tests point it at a server of their own.
    ask_url: str = "http://worker:8001"

    @property
    def push_plain_http_hosts(self) -> frozenset[str]:
        """Push hosts reached over plain http: the test stub, only when the config allows it."""
        return PUSH_TEST_HOSTS if self.push_allow_test_host else frozenset()


# (section, key) -> Config field
_FIELDS: dict[tuple[str, str], str] = {
    ("install", "timezone"): "timezone",
    ("capture", "max_upload_mb"): "max_upload_mb",
    ("session", "days"): "session_days",
    ("worker", "cycle_seconds"): "cycle_seconds",
    ("backup", "time"): "backup_time",
    ("backup", "keep_nights"): "backup_keep_nights",
    ("backup", "drill_weekday"): "drill_weekday",
    ("import", "max_file_mb"): "import_max_file_mb",
    ("import", "date_keys"): "import_date_keys",
    ("import", "sample_size"): "import_sample_size",
    ("interpret", "base_url"): "interpret_base_url",
    ("push", "contact"): "push_contact",
    ("push", "allow_test_host"): "push_allow_test_host",
}
_INT_FIELDS = {
    "max_upload_mb",
    "session_days",
    "cycle_seconds",
    "backup_keep_nights",
    "import_max_file_mb",
    "import_sample_size",
}


def _check_base_url(where: str, value: str) -> None:
    """The key goes only to its provider (FR-19.3, pre-flight F28): https, or plain http only
    to the stack tests' stub service. The value is not repeated: it could hold a password."""
    refusal = ConfigError(
        f"{where} must be an https:// address (plain http:// only to the test stub "
        "openrouter-stub), with no user name, query or fragment"
    )
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        _ = url.port  # raises for a port that is not a number
    except ValueError:
        raise refusal from None
    if not host or url.username is not None or url.password is not None:
        raise refusal
    if url.query or url.fragment or "@" in url.netloc:
        raise refusal
    to_the_stub = url.scheme == "http" and host in PLAIN_HTTP_HOSTS
    if url.scheme != "https" and not to_the_stub:
        raise refusal


def _check(section: str, key: str, field: str, value: object) -> None:
    where = f"[{section}] {key}"
    if field == "push_allow_test_host":
        if not isinstance(value, bool):
            raise ConfigError(f"{where} must be true or false")
        return
    if field == "import_date_keys":
        ok = (
            isinstance(value, list)
            and bool(value)
            and all(isinstance(k, str) and k.strip() for k in value)
        )
        if not ok:
            raise ConfigError(f'{where} must be a non-empty list of names, like ["date"]')
        return
    if field in _INT_FIELDS:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{where} must be a whole number")
        if value < 1:
            raise ConfigError(f"{where} must be at least 1")
        if field == "max_upload_mb" and value > MAX_UPLOAD_MB_CEILING:
            raise ConfigError(
                f"{where} can be at most {MAX_UPLOAD_MB_CEILING}: the web front refuses any "
                f"upload larger than that, so {value} could not be kept"
            )
        return
    if not isinstance(value, str):
        raise ConfigError(f"{where} must be text")
    if field == "timezone":
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError, ValueError, OSError:
            raise ConfigError(f"{where} is not a known time zone name: {value!r}") from None
    elif field == "backup_time":
        parts = value.split(":")
        ok = (
            len(parts) == 2
            and all(len(p) == 2 and p.isascii() and p.isdigit() for p in parts)
            and int(parts[0]) < 24
            and int(parts[1]) < 60
        )
        if not ok:
            raise ConfigError(f"{where} must be a 24-hour time written HH:MM, got {value!r}")
    elif field == "interpret_base_url":
        _check_base_url(where, value)
    elif field == "push_contact":
        ok = (value.startswith("mailto:") and len(value) > 8 and "@" in value) or (
            value.startswith("https://") and len(value) > 8
        )
        if not ok or any(c.isspace() for c in value) or len(value) > 200:
            raise ConfigError(
                f"{where} must be a mailto: address or an https:// address, got {value!r}"
            )
    elif field == "drill_weekday" and value not in WEEKDAYS:
        raise ConfigError(f"{where} must be a lower-case weekday name, got {value!r}")


def load_config(path: Path = Path("/etc/clear/clear.toml")) -> Config:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return Config()
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    try:
        data: dict[str, Any] = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"{path} is not valid TOML: {e}") from e
    values: dict[str, object] = {}
    for section, body in data.items():
        if not isinstance(body, dict):
            raise ConfigError(f"unknown setting {section!r} (settings belong inside a [section])")
        for key, value in body.items():
            field = _FIELDS.get((section, key))
            if field is None:
                raise ConfigError(f"unknown setting {key!r} in [{section}]")
            _check(section, key, field, value)
            if field == "interpret_base_url":
                value = str(value).rstrip("/")
            values[field] = tuple(value) if isinstance(value, list) else value
    return Config(**values)  # type: ignore[arg-type]
