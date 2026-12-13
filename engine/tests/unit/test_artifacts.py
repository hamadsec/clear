import hashlib
import io
import multiprocessing
import os
from pathlib import Path

import pytest

import clear.artifacts as artifacts_mod
from clear.artifacts import (
    ArtifactDamaged,
    ArtifactMissing,
    ArtifactStore,
    ReadOnlyStore,
    TooLarge,
)


def _put_payload(args: tuple[str, int]) -> tuple[str, int]:
    root, n = args
    return ArtifactStore(Path(root)).put(
        io.BytesIO(f"payload {n}".encode() * 1000), max_bytes=10**6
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


def test_put_into_existing_folders_succeeds(store: ArtifactStore) -> None:
    d = hashlib.sha256(b"a").hexdigest()
    store.path(d).parent.mkdir(parents=True)  # folders already made by someone else
    assert store.put(io.BytesIO(b"a"), max_bytes=10)[0] == d
    store.verify(d)


def test_concurrent_puts_all_succeed(tmp_path: Path) -> None:
    root = str(tmp_path / "artifacts")
    ArtifactStore(Path(root))
    with multiprocessing.get_context("spawn").Pool(8) as pool:
        results = pool.map(_put_payload, [(root, n) for n in range(32)], chunksize=1)
    store = ArtifactStore(Path(root))
    assert sorted(store.digests()) == sorted(d for d, _ in results)
    assert not any((store.root / "tmp").iterdir())


def test_fr_1_4_existing_file_is_fsynced_again(
    store: ArtifactStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.put(io.BytesIO(b"same"), max_bytes=10)
    files: list[Path] = []
    dirs: list[Path] = []
    monkeypatch.setattr(artifacts_mod, "_fsync_file", files.append)
    monkeypatch.setattr(artifacts_mod, "_fsync_dir", dirs.append)
    d, _ = store.put(io.BytesIO(b"same"), max_bytes=10)
    assert files == [store.path(d)]
    assert dirs == [store.path(d).parent]


def test_set_aside_and_restore(store: ArtifactStore) -> None:
    digest, _ = store.put(io.BytesIO(b"abc"), max_bytes=100)
    aside = store.set_aside(digest)
    assert aside is not None and aside.exists()
    assert not store.path(digest).exists()
    assert list(store.digests()) == []
    store.restore(digest, aside)
    store.verify(digest)
    assert list(store.digests()) == [digest]


def test_set_aside_of_absent_file_is_none(store: ArtifactStore) -> None:
    assert store.set_aside("c" * 64) is None


def test_writer_stores_chunks_as_they_come(store: ArtifactStore) -> None:
    data = os.urandom(3 * 1024 * 1024)
    with store.writer(max_bytes=len(data)) as w:
        for i in range(0, len(data), 65536):
            w.write(data[i : i + 65536])
    assert (w.digest, w.size) == (hashlib.sha256(data).hexdigest(), len(data))
    assert store.path(w.digest).read_bytes() == data
    assert not any((store.root / "tmp").iterdir())


def test_writer_over_the_limit_keeps_nothing(store: ArtifactStore) -> None:
    with pytest.raises(TooLarge), store.writer(max_bytes=100) as w:
        w.write(b"x" * 60)
        w.write(b"x" * 60)
    assert list(store.digests()) == []
    assert not any((store.root / "tmp").iterdir())


def test_writer_failure_in_the_caller_keeps_nothing(store: ArtifactStore) -> None:
    with pytest.raises(RuntimeError), store.writer(max_bytes=100) as w:
        w.write(b"half")
        raise RuntimeError("the upload was cut off")
    assert list(store.digests()) == []
    assert not any((store.root / "tmp").iterdir())


def test_writer_digest_is_unknown_until_finished(store: ArtifactStore) -> None:
    with store.writer(max_bytes=100) as w:
        w.write(b"abc")
        with pytest.raises(RuntimeError):
            _ = w.digest
    assert w.digest == hashlib.sha256(b"abc").hexdigest()


def test_put_and_writer_share_one_write_path(
    store: ArtifactStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    used: list[int] = []
    real = ArtifactStore.writer

    def spy(self: ArtifactStore, *, max_bytes: int) -> artifacts_mod.ArtifactWriter:
        used.append(max_bytes)
        return real(self, max_bytes=max_bytes)

    monkeypatch.setattr(ArtifactStore, "writer", spy)
    store.put(io.BytesIO(b"abc"), max_bytes=10)
    assert used == [10]


def test_a_read_only_store_creates_no_folder(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    ArtifactStore(root, readonly=True)
    assert not root.exists()


def test_a_read_only_store_reads_and_refuses_every_change(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    digest, _ = ArtifactStore(root).put(io.BytesIO(b"made-up bytes"), max_bytes=100)
    ro = ArtifactStore(root, readonly=True)
    ro.verify(digest)
    assert list(ro.digests()) == [digest]
    with pytest.raises(ReadOnlyStore):
        ro.writer(max_bytes=10)
    with pytest.raises(ReadOnlyStore):
        ro.remove(digest)
    with pytest.raises(ReadOnlyStore):
        ro.set_aside(digest)
    with pytest.raises(ReadOnlyStore):
        ro.restore(digest, root / "tmp" / "x")
    assert ro.path(digest).is_file()


def test_a_reused_file_gets_a_fresh_modified_time(store: ArtifactStore) -> None:
    """A sweep of old unreferenced files must not take a file a writer has just reused."""
    digest, _ = store.put(io.BytesIO(b"made-up reused bytes"), max_bytes=10**6)
    old = 1_000_000_000_000_000_000
    os.utime(store.path(digest), ns=(old, old))
    store.put(io.BytesIO(b"made-up reused bytes"), max_bytes=10**6)
    assert store.path(digest).stat().st_mtime_ns > old


def test_a_file_swept_while_it_is_written_again_is_written_anew(
    store: ArtifactStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer's touch is its existence test: a file gone by then is put back, not lost."""
    digest, _ = store.put(io.BytesIO(b"made-up swept bytes"), max_bytes=10**6)
    real_utime = os.utime

    def swept_first(path: object, *args: object, **kwargs: object) -> None:
        store.path(digest).unlink(missing_ok=True)  # a sweep, just before the touch
        real_utime(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "utime", swept_first)
    assert store.put(io.BytesIO(b"made-up swept bytes"), max_bytes=10**6)[0] == digest
    monkeypatch.undo()
    store.verify(digest)
    assert list((store.root / "tmp").iterdir()) == []
