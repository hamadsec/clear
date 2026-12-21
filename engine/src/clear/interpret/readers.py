"""Reading by code: what each item has to read, and the text of PDF and Word files.

`plan_for` is a fixed table (no plugin mechanism, SRS 14). Text items are data: they are never
run, rendered or parsed as HTML (STATE item 7). PDF text is read by pypdf in a child process with
its own memory, time and output caps (`_pdf_child.py`), so a hostile PDF ends the child and never
the worker. Word text is read here with the standard library only, as a stream, with every size
bounded before it is read. No content goes to a log or into an error's text: a `NotReadable`
carries only one of the fixed sentences below.
"""

import json
import struct
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

from clear.interpret.points import IMAGE_TYPES, PHOTO_TYPE
from clear.items import Item

Plan = Literal["derive_text", "read_image", "transcribe", "pdf", "docx", "nothing"]

PDF_MAX_PAGES = 300
TEXT_MAX_CHARS = 1_000_000
DOCX_XML_MAX_BYTES = 30 * 1024 * 1024
PDF_CHILD_MEMORY = 256 * 1024 * 1024
PDF_CHILD_SECONDS = 60
# A Word file's directory: a real one has tens of entries. Checked before zipfile lists it, so a
# hostile directory of millions of entries is never held in memory.
DOCX_MAX_ENTRIES = 10_000
DOCX_DIR_MAX_BYTES = 1024 * 1024
# Element nesting in word/document.xml. Word's own is far under 100 (tables in text boxes);
# past this, expat's open-tag stack would grow with the input inside the worker (review C1).
DOCX_MAX_DEPTH = 256
# Wall time for the in-process Word parse, checked between 64 KiB chunks.
DOCX_PARSE_SECONDS = 30

PDF_CHILD = Path(__file__).with_name("_pdf_child.py")
WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

NO_FILE = "a file Clear cannot read"
NO_READER = "no reader for this kind of file"
LOCKED = "locked items are never read"
PROTECTED = "protected with a password"
NOT_PDF = "could not be read as a PDF"
NOT_WORD = "could not be read as a Word file"
TOO_LARGE = "too large or too complex to read"
# For interpret_state.reason when a PDF is longer than PDF_MAX_PAGES (pre-flight F21).
PAGES_CUT = f"only the first {PDF_MAX_PAGES} pages were read"

_CHILD_EXIT_TOO_LARGE = 3
_READ_CHUNK = 64 * 1024


class NotReadable(Exception):
    """A file code cannot read; `reason` is a fixed sentence, never content."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class PdfText:
    """`pages` is the file's page count; at most PDF_MAX_PAGES of them are read. A page read
    with fewer than 20 non-space characters counts in `scanned_pages`. `truncated` is true when
    pages or text were cut at their caps."""

    text: str
    pages: int
    scanned_pages: int
    truncated: bool = False


def _bare(media_type: str) -> str:
    return media_type.split(";", 1)[0].strip().lower()


def plan_for(item: Item) -> tuple[Plan, str | None]:
    """What an item has to read: the plan, and a reason when the plan is "nothing"."""
    if item.layer == "locked":  # never selected (FR-19.5); a third fence, not the first
        return "nothing", LOCKED
    media_type = _bare(item.media_type)
    match item.form:
        case "text":
            return "derive_text", None
        case "image":
            if media_type in IMAGE_TYPES:
                return "read_image", None
            return "nothing", PHOTO_TYPE
        case "audio":
            return "transcribe", None
        case "document" if media_type == "application/pdf":
            return "pdf", None
        case "document" if media_type == WORD:
            return "docx", None
        case "file":
            return "nothing", NO_FILE
    return "nothing", NO_READER


# --- PDF --------------------------------------------------------------------------------------


def child_command(path: Path) -> list[str]:
    """The child, by file path under -I (pre-flight F3). Only the path crosses, never bytes."""
    return [
        sys.executable,
        "-I",
        str(PDF_CHILD),
        str(path),
        str(PDF_CHILD_MEMORY),
        str(PDF_MAX_PAGES),
        str(TEXT_MAX_CHARS),
        str(PDF_CHILD_SECONDS),
    ]


def pdf_text(path: Path) -> PdfText:
    """The text of a PDF, read by pypdf in a child process. Raises NotReadable."""
    out_cap = TEXT_MAX_CHARS * 6 + 65536  # JSON escaping: at worst 6 bytes a character
    # Output goes to an unnamed temporary file, not a pipe: the child's RLIMIT_FSIZE bounds it,
    # and the parent reads at most out_cap + 1 bytes. stderr (pypdf's warnings) is discarded.
    with tempfile.TemporaryFile() as out:
        returncode: int | None = None
        try:
            returncode = subprocess.run(  # noqa: S603  our own script, by path, no shell
                child_command(path),
                # No environment from the worker (review M3); C.UTF-8 pins stdout's encoding.
                env={"LANG": "C.UTF-8"},
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.DEVNULL,
                timeout=PDF_CHILD_SECONDS,
                check=False,
            ).returncode
        except subprocess.TimeoutExpired:
            pass  # the child was killed; raised below, outside the handler
        if returncode is None:
            raise NotReadable(TOO_LARGE)
        if returncode < 0 or returncode == _CHILD_EXIT_TOO_LARGE:
            raise NotReadable(TOO_LARGE)  # killed: memory, CPU time or output cap (F17)
        out.seek(0)
        raw = out.read(out_cap + 1)
    if len(raw) > out_cap:
        raise NotReadable(TOO_LARGE)
    if returncode != 0:
        raise NotReadable(NOT_PDF)
    return _parse_child(raw)


def _parse_child(raw: bytes) -> PdfText:
    reply: object = None
    try:
        reply = json.loads(raw)
    except ValueError:
        pass  # raised below, outside the handler: JSONDecodeError.doc holds the output
    if not isinstance(reply, dict):
        raise NotReadable(NOT_PDF)
    if reply.get("error") == "encrypted":
        raise NotReadable(PROTECTED)
    text, pages, scanned = reply.get("text"), reply.get("pages"), reply.get("scanned")
    truncated = reply.get("truncated")
    if not (
        isinstance(text, str)
        and type(pages) is int
        and type(scanned) is int
        and isinstance(truncated, bool)
        and 0 <= scanned <= pages
    ):
        raise NotReadable(NOT_PDF)
    return PdfText(
        text=text[:TEXT_MAX_CHARS],
        pages=pages,
        scanned_pages=scanned,
        truncated=truncated or len(text) > TEXT_MAX_CHARS,
    )


# --- Word -------------------------------------------------------------------------------------

_W_NAMESPACES = (
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",  # Strict Open XML
)
_P = frozenset(f"{{{ns}}}p" for ns in _W_NAMESPACES)
_T = frozenset(f"{{{ns}}}t" for ns in _W_NAMESPACES)
_TAB = frozenset(f"{{{ns}}}tab" for ns in _W_NAMESPACES)
_BR = frozenset(f"{{{ns}}}br" for ns in _W_NAMESPACES)
# Alternate content repeats a text box in its fallback; only the first choice is read.
_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"

_EOCD = struct.Struct("<4s4H2LH")
_EOCD_SIG = b"PK\x05\x06"
_ZIP64_LOCATOR_SIG = b"PK\x06\x07"


class _Refused(Exception):
    pass


class _TooDeep(Exception):
    pass


class _WordText:
    """An ElementTree parser target that keeps only paragraph text. Nothing else is built, so
    memory follows the text kept (at most about `max_chars`), not the size of the XML."""

    def __init__(self, max_chars: int) -> None:
        self.max_chars = max_chars
        self.size = 0
        self.out: list[str] = []
        self.open: list[list[str]] = []
        self.paragraphs = 0
        self.in_t = 0
        self.skip = 0
        self.done = False  # past the cap: nothing more is kept
        self.depth = 0

    def _add(self, s: str) -> None:
        if self.open and not self.skip and self.size <= self.max_chars:
            self.open[-1].append(s)
            self.size += len(s)

    def start(self, tag: str, attrib: dict[str, str]) -> None:
        self.depth += 1
        if self.depth > DOCX_MAX_DEPTH:
            raise _TooDeep
        if tag == _FALLBACK:
            self.skip += 1
        elif tag in _P:
            self.open.append([])
        elif tag in _T:
            self.in_t += 1
        elif tag in _TAB:
            self._add("\t")
        elif tag in _BR:
            self._add("\n")

    def end(self, tag: str) -> None:
        self.depth -= 1
        if tag == _FALLBACK:
            self.skip -= 1
        elif tag in _P and self.open:
            text = "".join(self.open.pop())
            if self.skip or self.done:
                return
            if self.paragraphs:
                self.out.append("\n")
                self.size += 1
            self.out.append(text)
            self.paragraphs += 1
            self.done = self.size > self.max_chars
        elif tag in _T:
            self.in_t -= 1

    def data(self, data: str) -> None:
        if self.in_t:
            self._add(data)

    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        # A Word part never has a DOCTYPE. Refusing it refuses every entity declaration, so
        # neither entity expansion ("billion laughs") nor an external entity is ever reached.
        raise _Refused

    def close(self) -> None:
        pass

    def text(self) -> str:
        return "".join(self.out)[: self.max_chars]


def _check_directory(f: BinaryIO) -> None:
    """Bound the zip directory before zipfile reads it, finding the end record the way zipfile
    does (no comment first, else the last signature in the final 64 KiB)."""
    f.seek(0, 2)
    size = f.tell()
    if size < _EOCD.size:
        raise NotReadable(NOT_WORD)
    f.seek(size - _EOCD.size)
    tail = f.read(_EOCD.size)
    base = size - _EOCD.size
    if not (tail[:4] == _EOCD_SIG and tail[-2:] == b"\x00\x00"):
        start = max(size - (1 << 16) - _EOCD.size, 0)
        f.seek(start)
        tail = f.read()
        at = tail.rfind(_EOCD_SIG)
        if at < 0 or len(tail) - at < _EOCD.size:
            raise NotReadable(NOT_WORD)
        tail, base = tail[at:], start + at
    _, _, _, _, entries, dir_size, dir_offset, _ = _EOCD.unpack_from(tail)
    if base >= 20:
        f.seek(base - 20)
        if f.read(4) == _ZIP64_LOCATOR_SIG:
            raise NotReadable(TOO_LARGE)  # zipfile would take the zip64 sizes instead
    if entries == 0xFFFF or dir_size == 0xFFFFFFFF or dir_offset == 0xFFFFFFFF:
        raise NotReadable(TOO_LARGE)
    if entries > DOCX_MAX_ENTRIES or dir_size > DOCX_DIR_MAX_BYTES:
        raise NotReadable(TOO_LARGE)
    f.seek(0)


def docx_text(path: Path) -> str:
    """The text of a Word (.docx) file: paragraphs joined by newlines. Raises NotReadable.

    The NotReadable is raised after every handler has ended, so no parser or zip error (whose
    text or attributes can hold part of the file) rides along on its context."""
    reason: str
    try:
        return _docx_text(path)
    except NotReadable as e:
        reason = e.reason
    except MemoryError, _TooDeep:
        reason = TOO_LARGE
    except (
        _Refused,
        ET.ParseError,
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        NotImplementedError,
        RuntimeError,
        EOFError,
        OSError,
        ValueError,
        UnicodeError,
        struct.error,
    ):
        reason = NOT_WORD
    raise NotReadable(reason)


def _docx_text(path: Path) -> str:
    with path.open("rb") as f:
        _check_directory(f)
        with zipfile.ZipFile(f) as z:
            if "word/document.xml" not in z.namelist():
                raise NotReadable(NOT_WORD)
            info = z.getinfo("word/document.xml")
            if info.file_size > DOCX_XML_MAX_BYTES:
                raise NotReadable(TOO_LARGE)
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise NotReadable(NOT_WORD)
            target = _WordText(TEXT_MAX_CHARS)
            # Safe here (S314): the target builds no tree, any DOCTYPE is refused, and the
            # engine image's expat is at least 2.7.2 (test_expat_is_safe_version).
            parser = ET.XMLParser(target=target)  # noqa: S314
            read = 0
            deadline = time.monotonic() + DOCX_PARSE_SECONDS
            with z.open(info) as part:
                while chunk := part.read(_READ_CHUNK):
                    read += len(chunk)
                    if read > DOCX_XML_MAX_BYTES or time.monotonic() >= deadline:
                        raise NotReadable(TOO_LARGE)
                    parser.feed(chunk)
            parser.close()
            return target.text()
