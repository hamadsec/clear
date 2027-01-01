"""The VAPID key and token (Phase 5 Task 5, RFC 8292). Every key here is made up for the test."""

import base64
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from clear import __main__ as cli
from clear.remind import vapid

NOW = datetime(2027, 1, 5, 8, 0, tzinfo=UTC)
ENDPOINT = "https://web.push.apple.com/made-up-device-token-7702"


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def test_vapid_token_claims_and_signature() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    jwt = vapid.token(key, ENDPOINT, "https://github.com/hamadsec/clear", NOW)
    head, body, sig = jwt.split(".")
    assert "=" not in jwt
    assert json.loads(b64d(head)) == {"typ": "JWT", "alg": "ES256"}
    claims = json.loads(b64d(body))
    assert claims["aud"] == "https://web.push.apple.com"  # the origin, no path
    assert claims["sub"] == "https://github.com/hamadsec/clear"
    exp = datetime.fromtimestamp(claims["exp"], UTC)
    assert NOW < exp <= NOW + timedelta(hours=24)  # RFC 8292: at most 24 h ahead
    assert exp == NOW + timedelta(hours=12)
    raw = b64d(sig)
    assert len(raw) == 64  # JOSE: r and s, 32 bytes each, not DER
    der = encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:]))
    public = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), b64d(vapid.public_key_b64(key))
    )
    public.verify(der, f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))


def test_token_refuses_a_contact_that_is_not_mailto_or_https() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(ValueError):
        vapid.token(key, ENDPOINT, "someone@example.invalid", NOW)


def test_public_key_is_the_uncompressed_point_in_base64url() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    text = vapid.public_key_b64(key)
    assert "=" not in text and "+" not in text and "/" not in text
    raw = b64d(text)
    assert len(raw) == 65 and raw[0] == 4


def test_load_key_missing_or_empty_means_off(tmp_path: Path) -> None:
    assert vapid.load_key(tmp_path) is None
    (tmp_path / vapid.KEY_FILE).write_bytes(b"")
    assert vapid.load_key(tmp_path) is None
    (tmp_path / vapid.KEY_FILE).write_bytes(b"  \n")
    assert vapid.load_key(tmp_path) is None


def test_load_key_reads_a_new_key(tmp_path: Path) -> None:
    pem = vapid.new_key_pem()
    assert pem.startswith(b"-----BEGIN PRIVATE KEY-----")
    (tmp_path / vapid.KEY_FILE).write_bytes(pem)
    key = vapid.load_key(tmp_path)
    assert key is not None and isinstance(key.curve, ec.SECP256R1)


def test_load_key_refuses_another_curve_or_garbage(tmp_path: Path) -> None:
    other = ec.generate_private_key(ec.SECP384R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    (tmp_path / vapid.KEY_FILE).write_bytes(other)
    with pytest.raises(vapid.BadKey):
        vapid.load_key(tmp_path)
    (tmp_path / vapid.KEY_FILE).write_bytes(b"not a key at all")
    with pytest.raises(vapid.BadKey) as e:
        vapid.load_key(tmp_path)
    assert "not a key at all" not in str(e.value)


class _Out:
    def __init__(self, tty: bool) -> None:
        self.tty, self.written = tty, ""

    def isatty(self) -> bool:
        return self.tty

    def write(self, text: str) -> int:
        self.written += text
        return len(text)

    def flush(self) -> None:
        pass


def test_new_key_refuses_a_terminal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _Out(tty=True)
    monkeypatch.setattr(sys, "stdout", out)
    assert cli.main(["push", "new-key"]) == 2
    assert out.written == ""  # the key is never shown
    err = capsys.readouterr().err
    assert "redirect" in err
    # The worker's entrypoint is already `python -m clear`: `run` takes the command alone
    # (Task 7 found the old wording fails with "invalid choice: 'python'").
    assert "docker compose run --rm --no-deps -T worker push new-key > secrets/push_key.pem" in err
    assert "worker python -m clear" not in err


def test_new_key_prints_a_pem_when_redirected(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _Out(tty=False)
    monkeypatch.setattr(sys, "stdout", out)
    assert cli.main(["push", "new-key"]) == 0
    key = serialization.load_pem_private_key(out.written.encode(), password=None)
    assert isinstance(key, ec.EllipticCurvePrivateKey)
    assert isinstance(key.curve, ec.SECP256R1)
