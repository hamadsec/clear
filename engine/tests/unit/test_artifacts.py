import hashlib
import io
import os
from pathlib import Path

import pytest

from clear.artifacts import (
    ArtifactDamaged,
    ArtifactMissing,
    ArtifactStore,
    TooLarge,
)


@pytest.fixture
def store(tmp_path: Path) -> ArtifactStore:
    return ArtifactStore(tmp_path / "artifacts")


def test_con_6_2_same_bytes_stored_once(store: ArtifactStore) -> None:
    a = store.put(io.BytesIO(b"x" * 1000), max_bytes=10**6)
    b = store.put(io.BytesIO(b"x" * 1000), max_bytes=10**6)
    assert a == b == (hashlib.sha256(b"x" * 1000).hexdigest(), 1000)
    assert len(list(store.digests())) == 1
    assert not any((store.root / "tmp").iterdir())


def test_fr_8_1_bytes_come_back_exactly(store: ArtifactStore) -> None:
    data = os.urandom(3 * 1024 * 1024)
    d, size = store.put(io.BytesIO(data), max_bytes=10**7)
    assert size == len(data)
    assert d == hashlib.sha256(data).hexdigest()
    assert store.path(d).read_bytes() == data
    store.verify(d)


def test_con_6_3_truncated_file_is_reported(store: ArtifactStore) -> None:
    d, _ = store.put(io.BytesIO(b"hello world"), max_bytes=100)
    store.path(d).write_bytes(b"hello")
    with pytest.raises(ArtifactDamaged, match=d):
        store.verify(d)


def test_con_6_3_missing_file_is_reported(store: ArtifactStore) -> None:
    d, _ = store.put(io.BytesIO(b"hello world"), max_bytes=100)
    store.path(d).unlink()
    with pytest.raises(ArtifactMissing, match=d):
        store.verify(d)


def test_too_large_leaves_nothing_behind(store: ArtifactStore) -> None:
    with pytest.raises(TooLarge):
        store.put(io.BytesIO(b"x" * 101), max_bytes=100)
    assert list(store.digests()) == []
    assert not any((store.root / "tmp").iterdir())


def test_exactly_max_bytes_is_allowed(store: ArtifactStore) -> None:
    _, size = store.put(io.BytesIO(b"x" * 100), max_bytes=100)
    assert size == 100


def test_remove_then_verify_is_missing(store: ArtifactStore) -> None:
    d, _ = store.put(io.BytesIO(b"hello world"), max_bytes=100)
    store.remove(d)
    store.remove(d)  # removing twice is fine
    with pytest.raises(ArtifactMissing):
        store.verify(d)


def test_path_layout_and_digest_validation(store: ArtifactStore) -> None:
    d = hashlib.sha256(b"a").hexdigest()
    assert store.path(d) == store.root / d[0:2] / d[2:4] / d
    for bad in ["", "../../etc/passwd", d.upper(), d[:-1], d + "0"]:
        with pytest.raises(ValueError):
            store.path(bad)


def test_failed_read_removes_temp_file(store: ArtifactStore) -> None:
    class Broken(io.RawIOBase):
        def readable(self) -> bool:
            return True

        def read(self, size: int = -1) -> bytes:
            raise OSError("boom")

    with pytest.raises(OSError):
        store.put(Broken(), max_bytes=100)  # type: ignore[arg-type]
    assert not any((store.root / "tmp").iterdir())
