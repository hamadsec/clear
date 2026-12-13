"""Reading a source folder: walk it, classify every file, decide what is selected.

The folder is only ever read. Nothing is skipped because of its type (a fixed table below, not
a plugin point); a file is skipped only for a real reason.
"""

import os
import posixpath
import re
import unicodedata
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from clear.config import Config
from clear.items import storable_name

Kind = Literal["note", "document", "image", "audio", "text", "file"]
Group = Literal["notes", "documents", "photos", "audio", "other"]

GROUPS: dict[Kind, Group] = {
    "note": "notes",
    "document": "documents",
    "image": "photos",
    "audio": "audio",
    "text": "other",
    "file": "other",
}

# A note or text file larger than this is not read into memory as text; Task 3 keeps it as a file.
TEXT_CAP_BYTES = 1024 * 1024
OVER_TEXT_CAP = "over 1 MiB; kept as a file, not as text"

_UTF8 = "; charset=utf-8"
_OFFICE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_TYPES: dict[str, tuple[Kind, str]] = {
    ".md": ("note", "text/markdown" + _UTF8),
    ".markdown": ("note", "text/markdown" + _UTF8),
    ".pdf": ("document", "application/pdf"),
    ".docx": ("document", _OFFICE),
    ".doc": ("document", "application/msword"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".png": ("image", "image/png"),
    ".gif": ("image", "image/gif"),
    ".webp": ("image", "image/webp"),
    ".heic": ("image", "image/heic"),
    ".heif": ("image", "image/heif"),
    ".tif": ("image", "image/tiff"),
    ".tiff": ("image", "image/tiff"),
    ".m4a": ("audio", "audio/mp4"),
    ".mp3": ("audio", "audio/mpeg"),
    ".wav": ("audio", "audio/wav"),
    ".ogg": ("audio", "audio/ogg"),
    ".opus": ("audio", "audio/ogg"),
    ".txt": ("text", "text/plain" + _UTF8),
    ".csv": ("text", "text/csv" + _UTF8),
    ".tsv": ("text", "text/tab-separated-values" + _UTF8),
    ".html": ("text", "text/html" + _UTF8),
    ".htm": ("text", "text/html" + _UTF8),
    ".py": ("text", "text/x-python" + _UTF8),
    ".json": ("text", "application/json" + _UTF8),
    ".xml": ("text", "application/xml" + _UTF8),
    ".yaml": ("text", "application/yaml" + _UTF8),
    ".yml": ("text", "application/yaml" + _UTF8),
}
_SYSTEM_FILES = frozenset({"desktop.ini", "thumbs.db", ".ds_store"})


@dataclass(frozen=True)
class Found:
    rel_path: str
    size: int
    mtime_ns: int
    kind: Kind | None
    media_type: str | None
    reason: str | None  # why it is not imported (kind is None); else None
    attention: str | None  # a note for the report; never a reason to skip


def _classify(name: str) -> tuple[Kind, str]:
    return _TYPES.get(os.path.splitext(name)[1].lower(), ("file", "application/octet-stream"))


def group_of(rel_path: str) -> Group:
    """The group a file's name puts it in, by the fixed table above."""
    return GROUPS[_classify(posixpath.basename(rel_path))[0]]


def _attention(parts: list[str], kind: Kind | None, size: int) -> str | None:
    notes: list[str] = []
    if parts[-1].lower() in _SYSTEM_FILES:
        notes.append("a system file")
    else:
        hidden = next((p for p in parts if p.startswith(".")), None)
        if hidden is not None:
            notes.append(f"hidden ({hidden})")
    if kind in ("note", "text") and size > TEXT_CAP_BYTES:
        notes.append(OVER_TEXT_CAP)
    return "; ".join(notes) or None


def _found(entry: os.DirEntry[str], rel_parts: list[str], max_bytes: int, max_mb: int) -> Found:
    name = entry.name
    try:
        rel_fs = "/".join(rel_parts)
        rel_fs.encode("utf-8")
        valid_name = True
        rel = rel_fs
    except UnicodeEncodeError:
        valid_name = False
        rel = storable_name("/".join(rel_parts))
    try:
        st = entry.stat(follow_symlinks=False)
        size, mtime = st.st_size, st.st_mtime_ns
    except OSError:
        size, mtime = -1, 0  # listed anyway; it fails when it is read (Task 3)
    kind, media = _classify(name)
    reason: str | None = None
    if entry.is_symlink():
        reason = "a link; links are not followed"
    elif not valid_name:
        reason = "the file name is not valid text"
    elif size == 0:
        reason = "empty file"
    elif size > max_bytes:
        reason = f"larger than [import] max_file_mb ({max_mb} MB)"
    size = max(size, 0)
    attention = _attention(rel_parts, None if reason else kind, size)
    if reason:
        return Found(rel, size, mtime, None, None, reason, attention)
    return Found(rel, size, mtime, kind, media, None, attention)


def _unlistable(parts: list[str], e: OSError) -> Found:
    rel = storable_name("/".join(parts))
    reason = f"the folder {rel} cannot be read ({type(e).__name__}); its files are not listed"
    return Found(rel, 0, 0, None, None, reason, _attention(parts, None, 0))


def walk_source(root: Path, cfg: Config) -> list[Found]:
    """Every file under root (links listed, never followed), sorted by rel_path."""
    max_bytes = cfg.import_max_file_mb * 1024 * 1024
    out: list[Found] = []
    stack: list[tuple[str, list[str]]] = [(os.fspath(root), [])]
    while stack:
        folder, parts = stack.pop()
        try:
            with os.scandir(folder) as it:
                entries = list(it)
        except OSError as e:
            if parts:  # an unlistable folder is one accounted entry; the walk goes on
                out.append(_unlistable(parts, e))
                continue
            raise  # the root itself: nothing to import
        for entry in entries:
            here = [*parts, entry.name]
            if not entry.is_symlink() and entry.is_dir(follow_symlinks=False):
                stack.append((entry.path, here))
            else:
                out.append(_found(entry, here, max_bytes, cfg.import_max_file_mb))
    out.sort(key=lambda f: f.rel_path)
    return out


def select(found: list[Found], only: frozenset[Group]) -> list[Found]:
    """The same list; files outside the chosen groups are marked not selected."""
    out: list[Found] = []
    for f in found:
        if f.kind is not None and GROUPS[f.kind] not in only:
            reason = f"not selected for this batch ({GROUPS[f.kind]})"
            f = replace(f, kind=None, reason=reason)
        out.append(f)
    return out


# ----- content checks -----

_HEIF_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1"}
_NAMES = {
    "pdf": "a PDF",
    "docx": "a Word document",
    "doc": "a Word document",
    "jpeg": "a JPEG image",
    "png": "a PNG image",
    "gif": "a GIF image",
    "webp": "a WebP image",
    "tiff": "a TIFF image",
    "heic": "a HEIC image",
    "heif": "a HEIF image",
    "m4a": "an M4A audio file",
    "mp3": "an MP3 audio file",
    "wav": "a WAV audio file",
    "ogg": "an Ogg audio file",
}
_ALIASES = {"jpg": "jpeg", "tif": "tiff", "opus": "ogg"}


def _is_docx(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as z:
            return "word/document.xml" in z.namelist()
    except zipfile.BadZipFile:
        return False


def _looks_like(fmt: str, head: bytes) -> bool:
    match fmt:
        case "pdf":
            return b"%PDF-" in head[:1024]
        case "doc":
            return head.startswith(bytes.fromhex("D0CF11E0A1B11AE1"))
        case "jpeg":
            return head.startswith(b"\xff\xd8\xff")
        case "png":
            return head.startswith(b"\x89PNG\r\n\x1a\n")
        case "gif":
            return head[:6] in (b"GIF87a", b"GIF89a")
        case "webp":
            return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
        case "tiff":
            return head[:4] in (b"II*\0", b"MM\0*")
        case "heic" | "heif":
            return head[4:8] == b"ftyp" and head[8:12] in _HEIF_BRANDS
        case "m4a":
            return head[4:8] == b"ftyp"
        case "mp3":
            return head.startswith(b"ID3") or (
                len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0
            )
        case "wav":
            return head[:4] == b"RIFF" and head[8:12] == b"WAVE"
        case "ogg":
            return head.startswith(b"OggS")
    return True


def check_content(path: Path, kind: Kind, media_type: str) -> str | None:
    """None if the content fits the name, else the reason. Source read errors propagate."""
    if kind in ("note", "text", "file"):
        return None
    ext = path.suffix.lower().lstrip(".")
    fmt = _ALIASES.get(ext, ext)
    if fmt not in _NAMES:
        return None
    if fmt == "docx":
        ok = _is_docx(path)
    else:
        with path.open("rb") as fh:
            ok = _looks_like(fmt, fh.read(65536))
    return None if ok else f"the name says .{ext} but the content is not {_NAMES[fmt]}"


# ----- reading a note -----


class NotText(Exception):
    """The file cannot be kept as text: not valid UTF-8, or over the text cap."""


def read_note(path: Path) -> str:
    """The file as text, strictly UTF-8, so that text.encode('utf-8') is the file's bytes."""
    with path.open("rb") as fh:
        raw = fh.read(TEXT_CAP_BYTES + 1)  # never the whole of a large file
    if len(raw) > TEXT_CAP_BYTES:
        raise NotText(OVER_TEXT_CAP)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise NotText("not valid UTF-8") from e


# ----- front matter date -----


@dataclass(frozen=True)
class DateResult:
    when: datetime | None
    problem: str | None


_DATE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})"
    r"(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?(Z|[+-]\d{2}:\d{2})?)?"
)
# Front matter must close within the first FRONT_MATTER_MAX_CHARS characters of a note; a
# longer block is not front matter. Keeps the work on a note's head bounded whatever the note.
FRONT_MATTER_MAX_CHARS = 64 * 1024


def _front_matter(text: str) -> list[str] | None:
    text = text.removeprefix("\ufeff")
    head = text[:FRONT_MATTER_MAX_CHARS]
    lines = head.split("\n")
    if len(text) > len(head):
        lines.pop()  # the last line may be cut short by the cap
    if not lines or lines[0].rstrip("\r") != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].rstrip("\r") in ("---", "..."):
            return [ln.rstrip("\r") for ln in lines[1:i]]
    return None


def _parse_date(value: str, tz: str) -> datetime | None:
    m = _DATE.fullmatch(value)
    if m is None:
        return None
    y, mo, d, hh, mm, ss, zone = m.groups()
    try:
        if zone is None:
            local = datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0), int(ss or 0))
            return local.replace(tzinfo=ZoneInfo(tz)).astimezone(UTC)
        offset = timedelta(0)
        if zone != "Z":
            sign = -1 if zone[0] == "-" else 1
            offset = sign * timedelta(hours=int(zone[1:3]), minutes=int(zone[4:6]))
        aware = datetime(
            int(y), int(mo), int(d), int(hh or 0), int(mm or 0), int(ss or 0),
            tzinfo=timezone(offset),
        )  # fmt: skip
        return aware.astimezone(UTC)
    except ValueError, OverflowError:
        return None


def _key_line(line: str) -> tuple[str, str] | None:
    """`key: value` split at the first colon, with string operations only (linear).

    No key line: no colon, or a line starting with a colon, `#` or white space.
    """
    if not line or line[0] in ":#" or line[0].isspace():
        return None
    key, colon, value = line.partition(":")
    if not colon:
        return None
    return key.rstrip(), value.strip()


def front_matter_date(text: str, keys: tuple[str, ...], tz: str) -> DateResult:
    body = _front_matter(text)
    if body is None:
        return DateResult(None, None)
    found: dict[str, tuple[str, str]] = {}
    for line in body:
        key_line = _key_line(line)
        if key_line is not None:
            found.setdefault(key_line[0].lower(), key_line)
    for key in keys:
        hit = found.get(key.lower())
        if hit is None:
            continue
        name, value = hit
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1].strip()
        when = _parse_date(value, tz)
        if when is None:
            return DateResult(None, f"front matter {name} is not a date: {value[:40]}")
        return DateResult(when, None)
    return DateResult(None, None)


# ----- links -----

# Linear by construction: every quantifier is bounded, and there is no "[" inside a link's
# brackets or target, so an attempt that starts at a "[" stops at the next one. A link whose text or
# target is longer than MAX_LINK_CHARS is not a link. (Cost: `[a](x[y)` is not recognised.)
MAX_LINK_CHARS = 2048
_N = MAX_LINK_CHARS
_LINK = re.compile(
    rf"!?\[\[(?P<wiki>[^\[\]\n]{{1,{_N}}})\]\]"
    rf"|!?\[[^\[\]\n]{{0,{_N}}}\]\((?P<md>(?:<[^>\[\n]{{0,{_N}}}>|[^)<\[\n]){{0,{_N}}})\)"
)
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]+:(?!\s)")


def _strip_title(target: str) -> str:
    """Remove a trailing ` "title"` or ` 'title'`, with string operations only."""
    target = target.rstrip()
    if len(target) >= 3 and target[-1] in "\"'":
        i = target.rfind(target[-1], 0, len(target) - 1)
        if i > 0 and target[i - 1].isspace():
            return target[:i].rstrip()
    return target


def note_links(text: str) -> list[str]:
    """Link targets as written, in order, without URLs."""
    out: list[str] = []
    for m in _LINK.finditer(text):
        if m.group("wiki") is not None:
            target = m.group("wiki").split("|", 1)[0].strip()
        else:
            target = m.group("md").strip()
            target = _strip_title(target)
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1]
        if _SCHEME.match(target):
            continue
        target = unquote(target.split("#", 1)[0]).strip()
        if target:
            out.append(target)
    return out


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


class PathIndex:
    """Finds the file a link points at, among the relative paths of a folder."""

    def __init__(self, paths: list[str]) -> None:
        self._exact: dict[str, str] = {}
        self._folded: dict[str, str] = {}
        self._names: dict[str, list[str]] = {}
        self._names_folded: dict[str, list[str]] = {}
        for p in sorted(paths):
            n = _nfc(p)
            self._exact.setdefault(n, p)
            self._folded.setdefault(n.lower(), p)
            base = posixpath.basename(n)
            self._names.setdefault(base, []).append(p)
            self._names_folded.setdefault(base.lower(), []).append(p)

    @classmethod
    def build(cls, rel_paths: Iterable[str]) -> PathIndex:
        return cls(list(rel_paths))

    @staticmethod
    def _shortest(paths: list[str]) -> str:
        return min(paths, key=len)  # min keeps the first of equals, and the list is sorted

    def _lookup(self, rel: str) -> str | None:
        n = _nfc(rel)
        return self._exact.get(n) or self._folded.get(n.lower())

    def resolve(self, target: str, note_rel: str) -> str | None:
        """The relative path the link points at, or None (also for a link to a note)."""
        if not posixpath.splitext(posixpath.basename(target))[1]:
            return None
        beside = posixpath.normpath(posixpath.join(posixpath.dirname(note_rel), target))
        from_root = posixpath.normpath(target.lstrip("/"))
        for cand in (beside, from_root):
            if cand == "." or cand == ".." or cand.startswith("../") or cand.startswith("/"):
                continue
            hit = self._lookup(cand)
            if hit is not None:
                return hit
        if "/" not in target:
            n = _nfc(target)
            if n in self._names:
                return self._shortest(self._names[n])
            if n.lower() in self._names_folded:
                return self._shortest(self._names_folded[n.lower()])
        return None
