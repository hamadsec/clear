"""Reading by code: what each item has to read, and the text of PDF and Word files.

`plan_for` is a fixed table (no plugin mechanism, SRS 14). Text items are data: they are never
run, rendered or parsed as HTML (STATE item 7). PDF and Word text are read in a child process
(`_read_child.py`) with its own memory, time and output caps, sealed against opening any file or
socket once the file is open, so a hostile file ends the child and never the worker: no PDF or
Word content is parsed inside the worker (review C-A). No content goes to a log or into an
error's text: a `NotReadable` carries only one of the fixed sentences below.
"""

import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from clear.interpret.points import IMAGE_TYPES, PHOTO_TYPE
from clear.items import Item

Plan = Literal["derive_text", "read_image", "transcribe", "pdf", "docx", "nothing"]
ChildKind = Literal["pdf", "docx"]

PDF_MAX_PAGES = 300
TEXT_MAX_CHARS = 1_000_000
DOCX_XML_MAX_BYTES = 30 * 1024 * 1024
# The PDF child's address space. Measured in the Phase 3 fix wave (docs/measurements.md): with a
# sent file streamed, the worker peaks at about 94 MB (a voice note at the 20 MiB send cap) and
# keeps about 60 MB, so a child must fit beside that under the worker's limit. The limit was
# raised to 256 MB before release 0.3.0 so a real PDF heavier than the made-up ones still reads:
# 256 - 60 leaves 196; 192 MiB, a multiple of 32 below it. A made-up 30-page PDF needs about
# 72 MiB resident. Past the cap the child alone fails ("too large or too complex to read").
PDF_CHILD_MEMORY = 192 * 1024 * 1024
PDF_CHILD_SECONDS = 60
# The Word child's address space. It starts at about 24 MB (Python with zipfile and
# ElementTree, measured in the engine image) and a streamed parse of a real document needs a few
# MB more, plus the text kept (at most TEXT_MAX_CHARS). 96 MiB fits beside the about 60 MB the
# worker keeps under its 256 MB limit, so a hostile file that fills it cannot take the worker's
# container past its limit.
DOCX_CHILD_MEMORY = 96 * 1024 * 1024
DOCX_CHILD_SECONDS = 30
# A Word file's directory: a real one has tens of entries. Checked before zipfile lists it.
DOCX_MAX_ENTRIES = 10_000
DOCX_DIR_MAX_BYTES = 1024 * 1024
# Element nesting in word/document.xml. Word's own is far under 100 (tables in text boxes).
DOCX_MAX_DEPTH = 256

READ_CHILD = Path(__file__).with_name("_read_child.py")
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


# --- the child -------------------------------------------------------------------------------


def _limits(kind: ChildKind) -> dict[str, int]:
    if kind == "pdf":
        return {
            "memory": PDF_CHILD_MEMORY,
            "seconds": PDF_CHILD_SECONDS,
            "max_chars": TEXT_MAX_CHARS,
            "max_pages": PDF_MAX_PAGES,
        }
    return {
        "memory": DOCX_CHILD_MEMORY,
        "seconds": DOCX_CHILD_SECONDS,
        "max_chars": TEXT_MAX_CHARS,
        "xml_max_bytes": DOCX_XML_MAX_BYTES,
        "max_depth": DOCX_MAX_DEPTH,
        "max_entries": DOCX_MAX_ENTRIES,
        "max_dir_bytes": DOCX_DIR_MAX_BYTES,
    }


def child_command(kind: ChildKind, path: Path) -> list[str]:
    """The child, by file path under -I (pre-flight F3). Only the path crosses, never bytes."""
    limits = json.dumps(_limits(kind))
    return [sys.executable, "-I", str(READ_CHILD), kind, str(path), limits]


def _run_child(kind: ChildKind, path: Path, unreadable: str) -> dict[str, Any]:
    """The child's reply. Raises NotReadable, always outside a handler."""
    seconds = PDF_CHILD_SECONDS if kind == "pdf" else DOCX_CHILD_SECONDS
    out_cap = TEXT_MAX_CHARS * 6 + 65536  # JSON escaping: at worst 6 bytes a character
    # Output goes to an unnamed temporary file, not a pipe: the child's RLIMIT_FSIZE bounds it,
    # and the parent reads at most out_cap + 1 bytes. stderr (pypdf's warnings) is discarded.
    with tempfile.TemporaryFile() as out:
        returncode: int | None = None
        try:
            returncode = subprocess.run(  # noqa: S603  our own script, by path, no shell
                child_command(kind, path),
                # No environment from the worker (review M3); C.UTF-8 pins stdout's encoding.
                env={"LANG": "C.UTF-8"},
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.DEVNULL,
                timeout=seconds,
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
        raise NotReadable(unreadable)
    return _reply(raw, unreadable)


def _reply(raw: bytes, unreadable: str) -> dict[str, Any]:
    reply: object = None
    try:
        reply = json.loads(raw)
    except ValueError:
        pass  # raised below, outside the handler: JSONDecodeError.doc holds the output
    if not isinstance(reply, dict):
        raise NotReadable(unreadable)
    if reply.get("error") == "encrypted":
        raise NotReadable(PROTECTED)
    if "error" in reply:
        raise NotReadable(unreadable)
    return reply


# --- PDF --------------------------------------------------------------------------------------


def pdf_text(path: Path) -> PdfText:
    """The text of a PDF, read by pypdf in the child. Raises NotReadable."""
    return _parse_child(_run_child("pdf", path, NOT_PDF))


def _parse_child(reply: dict[str, Any]) -> PdfText:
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


def docx_text(path: Path) -> str:
    """The text of a Word (.docx) file, paragraphs joined by newlines, read by the standard
    library in the child. Raises NotReadable."""
    return docx_read(path)[0]


def docx_read(path: Path) -> tuple[str, bool]:
    """`docx_text`, and whether the text was cut at TEXT_MAX_CHARS (Task 5 review M2), so the
    caller can say so. Raises NotReadable."""
    reply = _run_child("docx", path, NOT_WORD)
    text, cut = reply.get("text"), reply.get("truncated", False)
    if not isinstance(text, str) or not isinstance(cut, bool):
        raise NotReadable(NOT_WORD)
    return text[:TEXT_MAX_CHARS], cut or len(text) > TEXT_MAX_CHARS
