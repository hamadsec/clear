"""The PDF and Word text readers, run as their own process by `readers.pdf_text` and
`readers.docx_text` (Architecture 6.6). No hostile file is ever parsed inside the worker.

Run by file path under `python -I` with no environment but LANG: it imports only the standard
library and pypdf, never `clear` (pre-flight F3). Before it reads anything it caps itself: the
kernel's OOM killer takes it first (`oom_score_adj` 1000, pre-flight F17), and its address
space, CPU time and output are bounded. Once the file is open it seals itself: no new file,
socket or pipe (review M3). A hostile file ends this process and never the worker.

    python -I _read_child.py pdf|docx <path> <limits as JSON>

It writes one JSON object to stdout: the reading, or {"error": "encrypted"|"unreadable"}. It
exits with 3 when the file is too large or too complex. Nothing else goes to stdout, and the
parent discards stderr, so no content reaches a log.
"""

import codecs
import importlib
import json
import os
import resource
import struct
import sys
import zipfile
from typing import Any, BinaryIO

# A page with fewer non-space characters than this, that draws a picture, is taken to be a scan.
SCANNED_BELOW = 20
EXIT_TOO_LARGE = 3
_READ_CHUNK = 64 * 1024  # fed to the XML parser at a time (defence in depth)


def _limit(memory: int, max_chars: int, seconds: int) -> None:
    try:
        with open("/proc/self/oom_score_adj", "w", encoding="ascii") as f:
            f.write("1000")
    except OSError:
        pass  # no /proc (not Linux): the address-space cap below still holds
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds))
    # Output: the text and its JSON escaping (at worst 6 bytes a character, `\\u0000`). Past this
    # the kernel ends the process (SIGXFSZ).
    cap = max_chars * 6 + 65536
    resource.setrlimit(resource.RLIMIT_FSIZE, (cap, cap))


# What each reader imports or looks up lazily while reading, loaded before the seal.
_WORD_MODULES = ("_elementtree", "pyexpat", "xml.etree.ElementTree", "xml.parsers.expat")
_PDF_MODULES = (
    "pypdf._cmap",
    "pypdf._configuration",
    "pypdf._text_extraction",
    "pypdf.filters",
    "pypdf.generic._image_inline",
    "pypdf.xmp",
    "zlib",
)
# Every codec pypdf names (its CMap table and text decoding), and the common ones an XML
# declaration may name, looked up before the seal.
_CODECS = (
    "ascii",
    "latin-1",
    "charmap",
    "utf-8",
    "utf-16",
    "utf-16-be",
    "utf-16-le",
    "cp437",  # zip member names without the UTF-8 flag
    "cp1250",
    "cp1252",
    "cp1254",
    "cp1257",
    "cp932",
    "cp950",
    "gb2312",
    "gbk",
    "gb18030",
)


def _seal(modules: tuple[str, ...]) -> None:
    """No new file or socket from here on (review M3). The child runs as the worker's user, so
    it could otherwise open the key files; once the file is open, RLIMIT_NOFILE is set at the
    lowest free descriptor, and every open, socket or pipe fails with EMFILE."""
    for name in modules:
        importlib.import_module(name)
    for codec in _CODECS:
        codecs.lookup(codec)
    fd = os.open(os.devnull, os.O_RDONLY)
    os.close(fd)
    resource.setrlimit(resource.RLIMIT_NOFILE, (fd, fd))


def _draws_image(page: Any) -> bool:
    """True when the page draws a picture: an image XObject in its resources (no parsing), or
    else an inline image in its content stream. Names only; nothing is decoded. A content stream
    that cannot be parsed draws nothing a scan model could read either."""
    try:
        xobjects = page["/Resources"]["/XObject"]
        if any(xobjects[name].get("/Subtype") == "/Image" for name in xobjects):
            return True
    except Exception:  # noqa: S110  no resources or an odd one: look at the content instead
        pass
    try:
        return len(page.images) > 0
    except Exception:
        return False


def _emit(obj: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    sys.stdout.flush()


def _pdf(path: str, limits: dict[str, int]) -> int:
    max_pages, max_chars = limits["max_pages"], limits["max_chars"]
    try:
        import pypdf

        reader = pypdf.PdfReader(path)
        if reader.is_encrypted and not reader.decrypt(""):
            _emit({"error": "encrypted"})
            return 0
        _seal(_PDF_MODULES)
        pages = len(reader.pages)
        parts: list[str] = []
        size = 0
        scanned = 0
        truncated = pages > max_pages
        for n in range(min(pages, max_pages)):
            page = reader.pages[n]
            text = page.extract_text() or ""
            # A scan is a short page that draws a picture (review I1, the lead's ruling): a
            # cover, a divider or a blank page is not sent to the scan model.
            if sum(1 for c in text if not c.isspace()) < SCANNED_BELOW and _draws_image(page):
                scanned += 1
            if size < max_chars:
                piece = ("\n\n" if parts else "") + text
                if size + len(piece) > max_chars:
                    piece = piece[: max_chars - size]
                    truncated = True
                parts.append(piece)
                size += len(piece)
            elif text:
                truncated = True
        _emit({"pages": pages, "scanned": scanned, "text": "".join(parts), "truncated": truncated})
        return 0
    except MemoryError, RecursionError:
        return EXIT_TOO_LARGE
    except Exception as exc:  # any failure to parse is "could not be read"
        if type(exc).__name__ in {"FileNotDecryptedError", "DependencyError"}:
            _emit({"error": "encrypted"})
        else:
            _emit({"error": "unreadable"})
        return 0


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
    """Not a Word file this reader will take: a DOCTYPE, an odd compression, no document."""


class _TooLarge(Exception):
    pass


class _WordText:
    """An ElementTree parser target that keeps only paragraph text. Nothing else is built, so
    memory follows the text kept (at most about `max_chars`), not the size of the XML."""

    def __init__(self, max_chars: int, max_depth: int) -> None:
        self.max_chars = max_chars
        self.max_depth = max_depth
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
        if self.depth > self.max_depth:
            raise _TooLarge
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


def _check_directory(f: BinaryIO, max_entries: int, max_dir_bytes: int) -> None:
    """Bound the zip directory before zipfile reads it, finding the end record the way zipfile
    does (no comment first, else the last signature in the final 64 KiB)."""
    f.seek(0, 2)
    size = f.tell()
    if size < _EOCD.size:
        raise _Refused
    f.seek(size - _EOCD.size)
    tail = f.read(_EOCD.size)
    base = size - _EOCD.size
    if not (tail[:4] == _EOCD_SIG and tail[-2:] == b"\x00\x00"):
        start = max(size - (1 << 16) - _EOCD.size, 0)
        f.seek(start)
        tail = f.read()
        at = tail.rfind(_EOCD_SIG)
        if at < 0 or len(tail) - at < _EOCD.size:
            raise _Refused
        tail, base = tail[at:], start + at
    _, _, _, _, entries, dir_size, dir_offset, _ = _EOCD.unpack_from(tail)
    if base >= 20:
        f.seek(base - 20)
        if f.read(4) == _ZIP64_LOCATOR_SIG:
            raise _TooLarge  # zipfile would take the zip64 sizes instead
    if entries == 0xFFFF or dir_size == 0xFFFFFFFF or dir_offset == 0xFFFFFFFF:
        raise _TooLarge
    if entries > max_entries or dir_size > max_dir_bytes:
        raise _TooLarge
    f.seek(0)


def _docx(path: str, limits: dict[str, int]) -> int:
    import xml.etree.ElementTree as ET

    no_memory = 1  # expat's XML_ERROR_NO_MEMORY
    try:
        with open(path, "rb") as f:
            _seal(_WORD_MODULES)
            _check_directory(f, limits["max_entries"], limits["max_dir_bytes"])
            with zipfile.ZipFile(f) as z:
                if "word/document.xml" not in z.namelist():
                    raise _Refused
                info = z.getinfo("word/document.xml")
                if info.file_size > limits["xml_max_bytes"]:
                    raise _TooLarge
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise _Refused
                target = _WordText(limits["max_chars"], limits["max_depth"])
                # Safe here (S314): the target builds no tree, any DOCTYPE is refused, nesting is
                # bounded, and expat is at least 2.7.2 (test_expat_is_safe_version). Memory and
                # time are bounded by this process's own caps.
                parser = ET.XMLParser(target=target)  # noqa: S314
                read = 0
                with z.open(info) as part:
                    while chunk := part.read(_READ_CHUNK):
                        read += len(chunk)
                        if read > limits["xml_max_bytes"]:
                            raise _TooLarge
                        parser.feed(chunk)
                parser.close()
                _emit({"text": target.text(), "truncated": target.size > target.max_chars})
                return 0
    except MemoryError, RecursionError, _TooLarge:
        return EXIT_TOO_LARGE
    except ET.ParseError as e:
        if e.code == no_memory:
            return EXIT_TOO_LARGE
        _emit({"error": "unreadable"})
        return 0
    except Exception:  # any other failure is "could not be read"
        _emit({"error": "unreadable"})
        return 0


def main(argv: list[str]) -> int:
    kind, path, limits = argv[1], argv[2], json.loads(argv[3])
    _limit(limits["memory"], limits["max_chars"], limits["seconds"])
    if kind == "pdf":
        return _pdf(path, limits)
    if kind == "docx":
        return _docx(path, limits)
    return 2


if __name__ == "__main__":
    os._exit(main(sys.argv))
