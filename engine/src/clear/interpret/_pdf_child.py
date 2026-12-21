"""The PDF text reader, run as its own process by `readers.pdf_text` (Architecture 6.6).

Run by file path under `python -I`: it imports only the standard library and pypdf, never
`clear` (pre-flight F3). It caps itself before pypdf is imported: the kernel's OOM killer takes
it first (`oom_score_adj` 1000, pre-flight F17), its address space, CPU time and output are
bounded, so a hostile PDF ends this process and never the worker.

    python -I _pdf_child.py <path> <memory bytes> <max pages> <max chars> <cpu seconds>

It writes one JSON object to stdout: {"pages", "scanned", "text", "truncated"} or {"error"}.
Nothing else goes to stdout, and the parent discards stderr, so no content reaches a log.
"""

import codecs
import importlib
import json
import os
import resource
import sys
from typing import Any

# A page with fewer non-space characters than this, that draws a picture, is taken to be a scan.
SCANNED_BELOW = 20
EXIT_TOO_LARGE = 3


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


# What pypdf imports or looks up lazily while reading pages, loaded before the seal.
_LAZY_MODULES = (
    "pypdf._cmap",
    "pypdf._configuration",
    "pypdf._text_extraction",
    "pypdf.filters",
    "pypdf.generic._image_inline",
    "pypdf.xmp",
    "zlib",
)
# Every codec pypdf names (its CMap table and text decoding), looked up before the seal.
_CODECS = (
    "ascii",
    "latin-1",
    "charmap",
    "utf-8",
    "utf-16",
    "utf-16-be",
    "utf-16-le",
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


def _seal() -> None:
    """No new file or socket from here on (review M3). The child runs as the worker's user, so
    it could otherwise open the key files; once the PDF is open, RLIMIT_NOFILE is set at the
    lowest free descriptor, and every open, socket or pipe fails with EMFILE."""
    for name in _LAZY_MODULES:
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


def main(argv: list[str]) -> int:
    path, memory, max_pages, max_chars = argv[1], int(argv[2]), int(argv[3]), int(argv[4])
    seconds = int(argv[5]) if len(argv) > 5 else 60
    _limit(memory, max_chars, seconds)
    try:
        import pypdf

        reader = pypdf.PdfReader(path)
        if reader.is_encrypted and not reader.decrypt(""):
            _emit({"error": "encrypted"})
            return 0
        _seal()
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


if __name__ == "__main__":
    os._exit(main(sys.argv))
