"""Made-up source folders and stand-ins shared by the import verify, report and run tests."""

import os
from pathlib import Path

from clear.imports.source import Group

ALL: frozenset[Group] = frozenset({"notes", "documents", "photos", "audio", "other"})
PNG = b"\x89PNG\r\n\x1a\n made-up picture"
OLD_NS = 1767225600_000000000  # 2026-01-01T00:00:00Z

NOTE_A = "---\ntitle: made-up\ndate: 2026-03-01\n---\nBody ![p](../pics/p.png)\n"


def make(path: Path, data: bytes, mtime_ns: int = OLD_NS) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, ns=(mtime_ns, mtime_ns))


def make_corpus(root: Path) -> Path:
    """Eleven made-up files: 2 notes, 3 pictures (2 the same), 1 pdf, text, an empty file."""
    make(root / "notes/a.md", NOTE_A.encode())
    make(root / "notes/b.md", b"\xef\xbb\xbfHello\r\nWorld\r\n")
    make(root / "pics/p.png", PNG)
    make(root / "pics/copy.png", PNG)
    make(root / "pics/q.png", PNG + b" two")
    make(root / "docs/r.pdf", b"%PDF-1.4 made-up")
    make(root / "data.csv", b"a,b\n1,2\n")
    make(root / "bad.csv", b"caf\xe9")
    make(root / "readme.txt", "Hyvää päivää\n".encode())
    make(root / "empty.txt", b"")
    make(root / "song.mp3", b"ID3 made-up audio")
    return root


def fake_mounts(where: Path, source: Path, *, options: str = "ro,relatime") -> Path:
    """A stand-in for /proc/mounts that lists `source` as a 9p share with `options`."""
    where.mkdir(parents=True, exist_ok=True)
    p = where / "mounts"
    name = source.as_posix().replace(" ", "\\040")
    p.write_text(
        "overlay / overlay rw,relatime 0 0\n"
        f"C:\\134made-up {name} 9p {options},dirsync,aname=drvfs 0 0\n"
    )
    return p
