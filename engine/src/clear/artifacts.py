"""Files named by their SHA-256 digest: captured photos and voice notes."""

import contextlib
import hashlib
import os
import re
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType
from typing import BinaryIO

CHUNK = 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")


class ArtifactMissing(Exception):
    pass


class ArtifactDamaged(Exception):
    pass


class TooLarge(Exception):
    pass


class ReadOnlyStore(Exception):
    """A change was asked of a store opened with readonly=True."""


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _check(digest: str) -> str:
    if not _DIGEST.fullmatch(digest):
        raise ValueError("digest must be 64 lowercase hex characters")
    return digest


class ArtifactStore:
    def __init__(self, root: Path, *, readonly: bool = False) -> None:
        """`readonly=True` creates no folder and refuses every change (ReadOnlyStore)."""
        self.root = root
        self.readonly = readonly
        self._tmp = root / "tmp"
        if not readonly:
            self._tmp.mkdir(parents=True, exist_ok=True)

    def _writable(self) -> None:
        if self.readonly:
            raise ReadOnlyStore(f"the artifact store at {self.root} was opened read-only")

    def path(self, digest: str) -> Path:
        _check(digest)
        return self.root / digest[0:2] / digest[2:4] / digest

    def writer(self, *, max_bytes: int) -> ArtifactWriter:
        """A context manager taking bytes chunk by chunk; see ArtifactWriter."""
        self._writable()
        return ArtifactWriter(self, max_bytes=max_bytes)

    def put(self, stream: BinaryIO, *, max_bytes: int) -> tuple[str, int]:
        """Store the stream; return (sha256 hex, size). Bytes are on disk when this returns."""
        with self.writer(max_bytes=max_bytes) as w:
            while chunk := stream.read(CHUNK):
                w.write(chunk)
        return w.digest, w.size

    def verify(self, digest: str) -> None:
        p = self.path(digest)
        h = hashlib.sha256()
        try:
            with p.open("rb") as f:
                while chunk := f.read(CHUNK):
                    h.update(chunk)
        except FileNotFoundError:
            raise ArtifactMissing(f"artifact {digest} is missing") from None
        if h.hexdigest() != digest:
            raise ArtifactDamaged(f"artifact {digest} does not match its digest")

    def remove(self, digest: str) -> None:
        self._writable()
        self.path(digest).unlink(missing_ok=True)

    def set_aside(self, digest: str) -> Path | None:
        """Move the file out of the store (into tmp/) and return where it went; None if absent."""
        self._writable()
        aside = self._tmp / f"{digest}.{uuid.uuid7()}.retracting"
        try:
            os.replace(self.path(digest), aside)
        except FileNotFoundError:
            return None
        return aside

    def restore(self, digest: str, aside: Path) -> None:
        self._writable()
        os.replace(aside, self.path(digest))

    def digests(self) -> Iterator[str]:
        for a in sorted(self.root.iterdir()):
            if a.name == "tmp" or not a.is_dir():
                continue
            for b in sorted(a.iterdir()):
                if not b.is_dir():
                    continue
                for f in sorted(b.iterdir()):
                    if f.is_file() and _DIGEST.fullmatch(f.name):
                        yield f.name


class ArtifactWriter:
    """Bytes written chunk by chunk, hashed as they come, kept only on a clean exit.

    On a clean exit the file is fsynced and renamed into place, and `digest` and `size` are
    set: the bytes are on disk. On any exception, or past `max_bytes` (TooLarge), the temporary
    file is removed and nothing is kept.
    """

    def __init__(self, store: ArtifactStore, *, max_bytes: int) -> None:
        self._store = store
        self._max_bytes = max_bytes
        self._hash = hashlib.sha256()
        self._size = 0
        self._digest: str | None = None
        self._file: BinaryIO | None = None
        self._tmp: Path | None = None

    def __enter__(self) -> ArtifactWriter:
        fd, tmp_name = tempfile.mkstemp(dir=self._store._tmp)
        self._tmp = Path(tmp_name)
        self._file = os.fdopen(fd, "wb")
        return self

    def write(self, chunk: bytes) -> None:
        if self._file is None:
            raise RuntimeError("the writer is not open")
        if self._size + len(chunk) > self._max_bytes:
            self._size += len(chunk)
            raise TooLarge(f"more than {self._max_bytes} bytes")
        self._size += len(chunk)
        self._hash.update(chunk)
        self._file.write(chunk)

    @property
    def digest(self) -> str:
        if self._digest is None:
            raise RuntimeError("the digest is known only after the writer has finished")
        return self._digest

    @property
    def size(self) -> int:
        if self._digest is None:
            raise RuntimeError("the size is known only after the writer has finished")
        return self._size

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            self._abort()
            return
        try:
            self._commit()
        except BaseException:
            self._abort()
            raise

    def _abort(self) -> None:
        if self._file is not None:
            with contextlib.suppress(OSError):
                self._file.close()
        if self._tmp is not None:
            self._tmp.unlink(missing_ok=True)

    def _commit(self) -> None:
        assert self._file is not None and self._tmp is not None  # noqa: S101 - set in __enter__
        self._file.flush()
        os.fsync(self._file.fileno())
        self._file.close()
        digest = self._hash.hexdigest()
        final = self._store.path(digest)
        try:
            # A fresh modified time: a sweep of old unreferenced files must not take a file
            # this write reuses before its row commits. Touching it is also the existence
            # test, so a file swept just before is written anew instead of lost.
            os.utime(final)
            reused = True
        except FileNotFoundError:
            reused = False
        if reused:
            self._tmp.unlink()
            # An earlier write may have crashed before its directory fsync.
            _fsync_file(final)
            _fsync_dir(final.parent)
        else:
            for d in (final.parent.parent, final.parent):
                d.mkdir(exist_ok=True)  # another process may create it first
                _fsync_dir(d.parent)
            os.replace(self._tmp, final)
            _fsync_dir(final.parent)
        self._digest = digest
