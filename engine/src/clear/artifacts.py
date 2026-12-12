"""Files named by their SHA-256 digest: captured photos and voice notes."""

import hashlib
import os
import re
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

CHUNK = 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")


class ArtifactMissing(Exception):
    pass


class ArtifactDamaged(Exception):
    pass


class TooLarge(Exception):
    pass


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
    def __init__(self, root: Path) -> None:
        self.root = root
        self._tmp = root / "tmp"
        self._tmp.mkdir(parents=True, exist_ok=True)

    def path(self, digest: str) -> Path:
        _check(digest)
        return self.root / digest[0:2] / digest[2:4] / digest

    def put(self, stream: BinaryIO, *, max_bytes: int) -> tuple[str, int]:
        """Store the stream; return (sha256 hex, size). Bytes are on disk when this returns."""
        h = hashlib.sha256()
        size = 0
        fd, tmp_name = tempfile.mkstemp(dir=self._tmp)
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as f:
                while chunk := stream.read(CHUNK):
                    size += len(chunk)
                    if size > max_bytes:
                        raise TooLarge(f"more than {max_bytes} bytes")
                    h.update(chunk)
                    f.write(chunk)
                f.flush()
                os.fsync(f.fileno())
            digest = h.hexdigest()
            final = self.path(digest)
            if final.exists():
                tmp.unlink()
                # An earlier put may have crashed before its directory fsync.
                _fsync_file(final)
                _fsync_dir(final.parent)
                return digest, size
            for d in (final.parent.parent, final.parent):
                d.mkdir(exist_ok=True)  # another process may create it first
                _fsync_dir(d.parent)
            os.replace(tmp, final)
            _fsync_dir(final.parent)
            return digest, size
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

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
        self.path(digest).unlink(missing_ok=True)

    def set_aside(self, digest: str) -> Path | None:
        """Move the file out of the store (into tmp/) and return where it went; None if absent."""
        aside = self._tmp / f"{digest}.{uuid.uuid7()}.retracting"
        try:
            os.replace(self.path(digest), aside)
        except FileNotFoundError:
            return None
        return aside

    def restore(self, digest: str, aside: Path) -> None:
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
