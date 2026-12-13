"""A made-up source folder with the awkward contents of a real one (Review Focus 2).

Everything here is invented: random bytes behind valid magic numbers, notes of made-up words,
names in English, Finnish and Urdu. Never the owner's material (FR-21.10).
"""

import os
import random
from dataclasses import dataclass, field
from pathlib import Path

MB = 1024 * 1024
# Modified times with a fraction of a second, in NTFS's 100 ns steps: the share must carry
# them to the second at least.
BASE_NS = 1_767_225_600_123_456_700  # 2026-01-01T00:00:00.1234567Z

_MAGIC = [
    ("png", b"\x89PNG\r\n\x1a\n"),
    ("jpg", b"\xff\xd8\xff\xe0"),
    ("pdf", b"%PDF-1.7\n"),
    ("mp3", b"ID3\x04\x00"),
    ("ogg", b"OggS\x00\x02"),
]
_FOLDERS = ["files", "kuvat ja äänet", "تصاویر"]  # English, Finnish, Urdu
_STEMS = ["made-up picture", "kesäpäivä öljy", "تصویر"]
_NOTE_FOLDERS = ["notes", "muistiinpanot", "یادداشتیں"]
_NOTE_STEMS = ["note", "päiväkirja", "یادداشت"]
_WORDS = ["lorem", "ipsum", "kissa", "koira", "ہوا", "پانی", "river", "stone", "valo", "yö"]


@dataclass
class CorpusFacts:
    """What two batches over the folder (other groups, then notes) must come to."""

    files: int = 0
    notes: int = 0
    others: int = 0
    empty: int = 0
    paths: list[str] = field(default_factory=list)

    @property
    def expected(self) -> dict[str, int]:
        return {
            "files": self.files,
            "others_imported": self.others,
            "notes_imported": self.notes,
            "skipped_real": self.empty,
            "failed": 0,
        }


class _Writer:
    def __init__(self, root: Path, rng: random.Random, facts: CorpusFacts) -> None:
        self.root, self.rng, self.facts = root, rng, facts

    def put(self, rel: str, data: bytes, *, note: bool = False) -> str:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        ns = BASE_NS + len(self.facts.paths) * 1_000_000_100
        os.utime(path, ns=(ns, ns))
        self.facts.paths.append(rel)
        self.facts.files += 1
        if not data:
            self.facts.empty += 1
        elif note:
            self.facts.notes += 1
        else:
            self.facts.others += 1
        return rel

    def words(self, n: int) -> str:
        return " ".join(self.rng.choice(_WORDS) for _ in range(n))


def make_corpus(root: Path, *, notes: int, files: int, seed: int) -> CorpusFacts:
    rng = random.Random(seed)  # noqa: S311 - made-up test data, not security
    facts = CorpusFacts()
    w = _Writer(root, rng, facts)

    binaries: list[str] = []
    for i in range(files):
        ext, magic = _MAGIC[i % len(_MAGIC)]
        size = rng.randint(MB // 5, 3 * MB)
        rel = f"{_FOLDERS[i % 3]}/{_STEMS[i % 3]} {i}.{ext}"
        binaries.append(w.put(rel, magic + rng.randbytes(size - len(magic))))

    for i in range(notes):
        folder, stem = _NOTE_FOLDERS[i % 3], _NOTE_STEMS[i % 3]
        lines = []
        if i % 3 == 0:
            lines += ["---", f"title: made-up {i}", f"date: 2026-0{1 + i % 9}-1{i % 10}", "---"]
        lines.append(f"Made-up note {i}: {w.words(12)}")
        if binaries and i % 4 == 0:
            target = binaries[i % len(binaries)]
            lines.append(f"![a made-up attachment](../{target.replace(' ', '%20')})")
        if i == 1:
            lines.append("[a link to nothing](made-up-missing.pdf)")
        text = "\n".join(lines) + "\n"
        if i % 5 == 2:
            text = text.replace("\n", "\r\n")
        data = text.encode("utf-8")
        if i == 0:
            data = b"\xef\xbb\xbf" + data
        w.put(f"{folder}/{stem} {i}.md", data, note=True)

    w.put("files/not really.pdf", b"This made-up file only says it is a PDF.\n")
    w.put("files/empty.txt", b"")
    w.put(".obsidian/app.json", b'{"made-up": true}\n')
    w.put(".obsidian/workspace.json", b'{"made-up": "workspace"}\n')
    w.put("archive.zip", b"PK\x05\x06" + bytes(18))
    w.put("data/taulukko.csv", "nimi,määrä\nomena,3\n".encode())
    w.put("data/page.html", b"<!doctype html><p>made-up page</p>\n")
    w.put("data/readme.txt", "ہیلو، made-up text.\n".encode())
    w.put("data/script.py", b"print('made-up')\n")
    w.put("data/NO-EXTENSION", rng.randbytes(1000))
    return facts
