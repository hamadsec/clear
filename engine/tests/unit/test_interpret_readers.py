"""Reading by code: what each item has to read, PDF text in a child process with limits, and Word
text through the standard library. Every hostile input is made up and generated in the test."""

import ast
import io
import json
import pyexpat
import struct
import subprocess
import sys
import time
import traceback
import tracemalloc
import zipfile
import zlib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from clear.interpret import readers
from clear.interpret.readers import NotReadable, PdfText, docx_text, pdf_text, plan_for
from clear.items import Item

MARKER = "zq-made-up-marker-7731"  # content that must never reach a log or an error
WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
INTERPRET = Path(readers.__file__).parent


def make_item(**overrides: Any) -> Item:
    base = Item(
        id="0193f0aa-0000-7000-8000-000000000001",
        form="text",
        layer="own",
        layer_basis="captured by the owner",
        layer_confirmed=False,
        origin="owner",
        actor="owner",
        captured_at="2026-12-01T10:00:00Z",
        recorded_at="2026-12-01T10:00:05Z",
        text="made-up note",
        artifact_digest=None,
        media_type="text/plain; charset=utf-8",
        byte_size=12,
        client_capture_id=None,
    )
    return replace(base, **overrides)


def file_item(form: Any, media_type: str) -> Item:
    return make_item(form=form, media_type=media_type, text=None, artifact_digest="c" * 64)


# --- plan_for ---------------------------------------------------------------------------------


def test_fr_14_text_items_are_derived_from_their_original() -> None:
    for media_type in (
        "text/plain; charset=utf-8",
        "text/csv; charset=utf-8",
        "text/html; charset=utf-8",
        "text/x-python; charset=utf-8",
        "text/markdown; charset=utf-8",
    ):
        assert plan_for(make_item(media_type=media_type)) == ("derive_text", None)


def test_file_items_have_nothing_to_read() -> None:
    item = file_item("file", "application/octet-stream")
    assert plan_for(item) == ("nothing", "a file Clear cannot read")


def test_each_kind_has_its_reader() -> None:
    assert plan_for(file_item("image", "image/jpeg")) == ("read_image", None)
    assert plan_for(file_item("image", "image/PNG")) == ("read_image", None)
    assert plan_for(file_item("audio", "audio/webm;codecs=opus")) == ("transcribe", None)
    assert plan_for(file_item("document", "application/pdf")) == ("pdf", None)
    assert plan_for(file_item("document", WORD)) == ("docx", None)
    assert plan_for(file_item("document", WORD + "; foo=bar")) == ("docx", None)


def test_photo_types_the_model_cannot_take_have_nothing_to_read() -> None:
    # Pre-flight F5: Phase 2 imports HEIC and TIFF as images.
    for media_type in ("image/heic", "image/heif", "image/tiff"):
        assert plan_for(file_item("image", media_type)) == (
            "nothing",
            "a photo type the reading model cannot take",
        )


def test_other_documents_have_no_reader() -> None:
    assert plan_for(file_item("document", "application/msword")) == (
        "nothing",
        "no reader for this kind of file",
    )


def test_locked_items_are_never_read() -> None:
    assert plan_for(make_item(layer="locked"))[0] == "nothing"
    assert plan_for(replace(file_item("document", "application/pdf"), layer="locked"))[0] == (
        "nothing"
    )


def test_html_is_never_parsed_or_rendered() -> None:
    # STATE item 7: text is data. No module of clear/interpret (readers.py, loop.py, ...) imports
    # an HTML parser or renderer.
    banned = {"html", "lxml", "bs4", "html5lib", "markdown", "xml.dom", "xml.sax"}
    for source in INTERPRET.glob("*.py"):
        for name in imported(source):
            assert not any(name == b or name.startswith(b + ".") for b in banned), (source, name)


def imported(source: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


# --- PDF --------------------------------------------------------------------------------------


def text_page(writer: PdfWriter, text: str) -> None:
    page = writer.add_blank_page(612, 792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    content = DecodedStreamObject()
    content.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)


def inline_image_page(writer: PdfWriter) -> None:
    """A page whose only content is an inline 2x2 grey image (BI ... ID ... EI)."""
    page = writer.add_blank_page(612, 792)
    content = DecodedStreamObject()
    content.set_data(b"q 500 0 0 700 50 50 cm BI /W 2 /H 2 /CS /G /BPC 8 ID \x00\x80\x80\xff EI Q")
    page[NameObject("/Contents")] = writer._add_object(content)


def image_page(writer: PdfWriter, caption: str = "") -> None:
    """A page that is only a picture: a 2x2 grey image, as a scanner would leave it, with an
    optional short typed caption."""
    page = writer.add_blank_page(612, 792)
    image = DecodedStreamObject()
    image.set_data(b"\x00\x80\x80\xff")
    image.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(2),
            NameObject("/Height"): NumberObject(2),
            NameObject("/ColorSpace"): NameObject("/DeviceGray"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/XObject"): DictionaryObject(
                {NameObject("/Im0"): writer._add_object(image)}
            ),
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
        }
    )
    content = DecodedStreamObject()
    text = f"BT /F1 12 Tf 72 30 Td ({caption}) Tj ET" if caption else ""
    content.set_data(f"q 500 0 0 700 50 50 cm /Im0 Do Q {text}".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)


def write_pdf(path: Path, writer: PdfWriter) -> Path:
    with path.open("wb") as f:
        writer.write(f)
    return path


def test_con_5_6_digital_pdf_read_by_code(tmp_path: Path) -> None:
    w = PdfWriter()
    text_page(w, "Made-up first page about the boiler service")
    text_page(w, "Second made-up page: invoice due on Friday")
    result = pdf_text(write_pdf(tmp_path / "a.pdf", w))
    assert result == PdfText(
        text="Made-up first page about the boiler service\n\n"
        "Second made-up page: invoice due on Friday",
        pages=2,
        scanned_pages=0,
    )
    assert result.truncated is False


def test_scanned_pdf_detected(tmp_path: Path) -> None:
    w = PdfWriter()
    text_page(w, "A made-up typed cover page with enough text on it")
    image_page(w)
    result = pdf_text(write_pdf(tmp_path / "s.pdf", w))
    assert result.pages == 2
    assert result.scanned_pages == 1
    assert result.text.startswith("A made-up typed cover page")


def test_a_short_page_counts_as_scanned_only_when_it_draws_an_image(tmp_path: Path) -> None:
    # Review I1 (lead's ruling, against the brief's "< 20 characters"): a cover, a divider or a
    # blank page draws no image, so it is not a scan, and the PDF is not sent to the scan model.
    w = PdfWriter()
    text_page(w, "A made-up typed page with plenty of text on it")
    text_page(w, "Chapter 2")  # a divider: 8 non-space characters, no image
    w.add_blank_page(612, 792)  # a blank page
    result = pdf_text(write_pdf(tmp_path / "t.pdf", w))
    assert (result.pages, result.scanned_pages) == (3, 0)
    assert result.text.startswith("A made-up typed page")


def test_a_short_page_with_an_image_counts_as_scanned(tmp_path: Path) -> None:
    w = PdfWriter()
    text_page(w, "A made-up typed page with plenty of text on it")
    image_page(w, caption="p. 2")
    inline_image_page(w)
    result = pdf_text(write_pdf(tmp_path / "n.pdf", w))
    assert (result.pages, result.scanned_pages) == (3, 2)


def test_review_focus_2_encrypted_pdf_not_readable(tmp_path: Path) -> None:
    w = PdfWriter()
    text_page(w, MARKER)
    w.encrypt("made-up-password", algorithm="RC4-128")
    with pytest.raises(NotReadable) as e:
        pdf_text(write_pdf(tmp_path / "e.pdf", w))
    assert e.value.reason == "protected with a password"


def test_pdf_with_only_an_owner_password_is_read(tmp_path: Path) -> None:
    # An empty user password opens the file, as in any PDF viewer.
    w = PdfWriter()
    text_page(w, "Made-up text behind an owner password only")
    w.encrypt("", owner_password="made-up-owner", algorithm="RC4-128")  # noqa: S106
    result = pdf_text(write_pdf(tmp_path / "o.pdf", w))
    assert result.text == "Made-up text behind an owner password only"


def test_review_focus_2_garbage_named_pdf_not_readable(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "g.pdf"
    path.write_bytes(f"%PDF-1.7\nnot really a PDF {MARKER}\n".encode())
    with pytest.raises(NotReadable) as e:
        pdf_text(path)
    assert e.value.reason == "could not be read as a PDF"
    assert MARKER not in str(e.value)
    out, err = capfd.readouterr()
    assert MARKER not in out + err


def test_empty_pdf_not_readable(tmp_path: Path) -> None:
    path = tmp_path / "empty.pdf"
    path.write_bytes(b"")
    with pytest.raises(NotReadable) as e:
        pdf_text(path)
    assert e.value.reason == "could not be read as a PDF"


def test_no_pdf_text_reaches_a_log(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    w = PdfWriter()
    text_page(w, f"Made-up {MARKER} text")
    assert MARKER in pdf_text(write_pdf(tmp_path / "m.pdf", w)).text
    out, err = capfd.readouterr()
    assert MARKER not in out + err


def fake_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    script = tmp_path / "fake_child.py"
    script.write_text(body, encoding="utf-8")
    monkeypatch.setattr(readers, "READ_CHILD", script)


def test_review_focus_2_pdf_child_is_killed_on_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_child(tmp_path, monkeypatch, "import time\ntime.sleep(60)\n")
    monkeypatch.setattr(readers, "PDF_CHILD_SECONDS", 1)
    started = time.monotonic()
    with pytest.raises(NotReadable) as e:
        pdf_text(tmp_path / "any.pdf")
    assert e.value.reason == "too large or too complex to read"
    assert time.monotonic() - started < 10


def test_review_focus_2_a_killed_child_is_too_large(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pre-flight F17: the kernel's OOM killer, SIGXCPU or SIGXFSZ end the child with a signal.
    fake_child(tmp_path, monkeypatch, "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n")
    with pytest.raises(NotReadable) as e:
        pdf_text(tmp_path / "any.pdf")
    assert e.value.reason == "too large or too complex to read"


def test_review_focus_2_child_output_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_child(tmp_path, monkeypatch, "import sys\nsys.stdout.write('x' * 2_000_000)\n")
    monkeypatch.setattr(readers, "TEXT_MAX_CHARS", 10)
    with pytest.raises(NotReadable) as e:
        pdf_text(tmp_path / "any.pdf")
    assert e.value.reason == "too large or too complex to read"


def test_child_reply_that_is_not_ours_is_not_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_child(tmp_path, monkeypatch, "print('[1, 2]')\n")
    with pytest.raises(NotReadable) as e:
        pdf_text(tmp_path / "any.pdf")
    assert e.value.reason == "could not be read as a PDF"


def test_review_focus_2_pdf_decompression_bomb_is_contained(tmp_path: Path) -> None:
    """A page whose content stream inflates to 400 MB of zeros, from 400 KB. pypdf stops
    inflating at its own 75 MB limit, inside the child's 256 MiB address space; the parent
    passes only the path. The page has no text and no image: blank, not a scan."""
    w = PdfWriter()
    page = w.add_blank_page(612, 792)
    bomb = zlib.compressobj(9)
    chunk = b"\x00" * (1 << 20)
    data = b"".join(bomb.compress(chunk) for _ in range(400)) + bomb.flush()
    stream = DecodedStreamObject()
    stream._data = data
    stream[NameObject("/Filter")] = NameObject("/FlateDecode")
    page[NameObject("/Contents")] = w._add_object(stream)
    path = write_pdf(tmp_path / "bomb.pdf", w)
    assert path.stat().st_size < 1_000_000
    assert pdf_text(path) == PdfText(text="", pages=1, scanned_pages=0)


def test_review_focus_2_pdf_child_out_of_memory_is_too_large(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real child under an address space too small even to import pypdf: MemoryError.
    monkeypatch.setattr(readers, "PDF_CHILD_MEMORY", 1024 * 1024)
    w = PdfWriter()
    text_page(w, "Made-up text long enough to count as a typed page")
    with pytest.raises(NotReadable) as e:
        pdf_text(write_pdf(tmp_path / "x.pdf", w))
    assert e.value.reason == "too large or too complex to read"


def test_pdf_over_the_page_cap_reads_the_first_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(readers, "PDF_MAX_PAGES", 2)
    w = PdfWriter()
    for n in ("one", "two", "three"):
        text_page(w, f"Made-up page number {n} with plenty of text")
    result = pdf_text(write_pdf(tmp_path / "long.pdf", w))
    assert result.pages == 3
    assert result.truncated is True
    assert "three" not in result.text
    assert "two" in result.text
    assert readers.PAGES_CUT == "only the first 300 pages were read"


def test_pdf_text_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(readers, "TEXT_MAX_CHARS", 10)
    w = PdfWriter()
    text_page(w, "Made-up page with more than ten characters")
    result = pdf_text(write_pdf(tmp_path / "c.pdf", w))
    assert result.text == "Made-up pa"
    assert result.truncated is True


def test_limits_are_the_planned_values() -> None:
    assert readers.PDF_MAX_PAGES == 300
    assert readers.TEXT_MAX_CHARS == 1_000_000
    assert readers.DOCX_XML_MAX_BYTES == 30 * 1024 * 1024
    assert readers.PDF_CHILD_MEMORY == 192 * 1024 * 1024  # raised before 0.3.0 (ruling I-1)
    assert readers.PDF_CHILD_SECONDS == 60


@pytest.mark.parametrize("kind", ["pdf", "docx"])
def test_read_child_runs_isolated_by_file_path(tmp_path: Path, kind: Any) -> None:
    # Pre-flight F3: by path under -I, so PYTHONPATH and the working folder play no part, and
    # the parent passes a path, never the file's bytes.
    command = readers.child_command(kind, tmp_path / "x")
    assert command[:3] == [sys.executable, "-I", str(INTERPRET / "_read_child.py")]
    assert "-m" not in command
    assert command[3:5] == [kind, str(tmp_path / "x")]
    assert json.loads(command[5])["memory"] in (192 << 20, 96 << 20)


def test_word_child_memory_cap_sits_well_under_the_worker() -> None:
    # Review C-A, Task 11: the Word child fits beside what the worker keeps (about 60 MB)
    # under its 256 MB mem_limit (compose.yaml).
    assert readers.DOCX_CHILD_MEMORY == 96 * 1024 * 1024
    assert readers.DOCX_CHILD_SECONDS == 30


def test_no_word_parsing_in_the_worker() -> None:
    # Review C-A: the parent module has no Word path left to call by mistake.
    names = imported(INTERPRET / "readers.py")
    assert not names & {"zipfile", "xml.etree.ElementTree", "xml.parsers.expat", "pyexpat"}
    assert not hasattr(readers, "_docx_text") and not hasattr(readers, "_WordText")


def test_read_child_imports_only_the_standard_library_and_pypdf() -> None:
    names = imported(INTERPRET / "_read_child.py")
    assert not any(n == "clear" or n.startswith("clear.") for n in names)
    assert {n.split(".")[0] for n in names} <= {
        "json",
        "os",
        "resource",
        "sys",
        "pypdf",
        "__future__",
        "typing",
        "codecs",
        "importlib",
        "struct",
        "xml",
        "zipfile",
    }


def test_pdf_child_sets_its_limits_before_pypdf_is_imported() -> None:
    # Pre-flight F17: oom_score_adj 1000 and RLIMIT_AS come first, so the kernel kills the child,
    # never the worker, and pypdf never runs unbounded.
    source = (INTERPRET / "_read_child.py").read_text(encoding="utf-8")
    first_pypdf = source.index("import pypdf") if "import pypdf" in source else None
    first_pypdf = source.index("from pypdf") if first_pypdf is None else first_pypdf
    for limit in ("oom_score_adj", "RLIMIT_AS", "RLIMIT_CPU", "RLIMIT_FSIZE"):
        assert source.index(limit) < first_pypdf, limit
    assert '"1000"' in source


def test_pdf_child_is_first_for_the_oom_killer(tmp_path: Path) -> None:
    if not Path("/proc/self/oom_score_adj").exists():
        pytest.skip("no /proc on this platform")
    w = PdfWriter()
    text_page(w, "Made-up text long enough to count as a typed page")
    pdf = write_pdf(tmp_path / "x.pdf", w)
    script = tmp_path / "peek.py"
    # Run the real child's set-up, then report what the kernel sees.
    child = (INTERPRET / "_read_child.py").read_text(encoding="utf-8")
    script.write_text(
        child.replace(
            "        import pypdf\n",
            "        import pypdf\n\n"
            "        sys.stderr.write(open('/proc/self/oom_score_adj').read())\n",
            1,
        ),
        encoding="utf-8",
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(script), *readers.child_command("pdf", pdf)[3:]],
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert done.stderr.decode().strip() == "1000"


# --- Word -------------------------------------------------------------------------------------


def document_xml(body: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'
    ).encode()


def write_docx(path: Path, xml: bytes, **extra: bytes) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", b"<Types/>")
        z.writestr("word/document.xml", xml)
        for name, data in extra.items():
            z.writestr(name, data)
    return path


def test_docx_paragraphs_runs_tabs_breaks(tmp_path: Path) -> None:
    body = (
        "<w:p><w:r><w:t>Hyvää huomenta, </w:t></w:r><w:r><w:t>äiti ja öljy</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Nimi</w:t><w:tab/><w:t>Määrä</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>ایک</w:t><w:br/><w:t>دو تین</w:t></w:r></w:p>"
        "<w:p/>"
        '<w:p><w:r><w:t xml:space="preserve"> spaced </w:t></w:r></w:p>'
    )
    text = docx_text(write_docx(tmp_path / "a.docx", document_xml(body)))
    assert text == "Hyvää huomenta, äiti ja öljy\nNimi\tMäärä\nایک\nدو تین\n\n spaced "


def test_docx_ignores_text_outside_runs(tmp_path: Path) -> None:
    body = (
        "<w:p><w:r><w:t>kept</w:t><w:delText>deleted</w:delText></w:r>"
        "<w:r><w:instrText>PAGE</w:instrText></w:r></w:p>"
    )
    assert docx_text(write_docx(tmp_path / "d.docx", document_xml(body))) == "kept"


def patch_declared_size(path: Path, size: int) -> None:
    """Rewrite word/document.xml's uncompressed size in the central directory."""
    data = bytearray(path.read_bytes())
    at = 0
    while True:
        at = data.index(b"PK\x01\x02", at)
        name_len = struct.unpack_from("<H", data, at + 28)[0]
        if bytes(data[at + 46 : at + 46 + name_len]) == b"word/document.xml":
            struct.pack_into("<L", data, at + 24, size)
            path.write_bytes(bytes(data))
            return
        at += 4


def test_review_focus_2_docx_zip_bomb_refused(tmp_path: Path) -> None:
    path = write_docx(tmp_path / "bomb.docx", document_xml("<w:p/>"))
    patch_declared_size(path, 1024 * 1024 * 1024)
    with pytest.raises(NotReadable) as e:
        docx_text(path)
    assert e.value.reason == "too large or too complex to read"


def test_docx_read_stops_at_the_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A real bomb: 8 MB of paragraphs in a few KB, with the bound set below it.
    monkeypatch.setattr(readers, "DOCX_XML_MAX_BYTES", 1024 * 1024)
    path = write_docx(tmp_path / "real.docx", document_xml("<w:p/>" * 1_400_000))
    assert path.stat().st_size < 100_000
    with pytest.raises(NotReadable) as e:
        docx_text(path)
    assert e.value.reason == "too large or too complex to read"


def test_docx_size_that_lies_low_is_not_readable(tmp_path: Path) -> None:
    path = write_docx(tmp_path / "lie.docx", document_xml("<w:p><w:r><w:t>x</w:t></w:r></w:p>"))
    patch_declared_size(path, 20)
    with pytest.raises(NotReadable) as e:
        docx_text(path)
    assert e.value.reason == "could not be read as a Word file"


def test_docx_billion_laughs_refused(tmp_path: Path) -> None:
    entities = '<!ENTITY lol0 "lol">' + "".join(
        f'<!ENTITY lol{n} "{f"&lol{n - 1};" * 10}">' for n in range(1, 10)
    )
    xml = (
        f'<?xml version="1.0"?><!DOCTYPE w:document [{entities}]>'
        f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>&lol9;</w:t></w:r></w:p>'
        "</w:body></w:document>"
    ).encode()
    started = time.monotonic()
    with pytest.raises(NotReadable) as e:
        docx_text(write_docx(tmp_path / "laughs.docx", xml))
    assert e.value.reason == "could not be read as a Word file"
    assert time.monotonic() - started < 5


def test_docx_external_entity_refused(tmp_path: Path) -> None:
    xml = (
        '<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p>'
        "</w:body></w:document>"
    ).encode()
    with pytest.raises(NotReadable) as e:
        docx_text(write_docx(tmp_path / "xxe.docx", xml))
    assert e.value.reason == "could not be read as a Word file"


def test_docx_that_is_not_a_zip_is_not_readable(tmp_path: Path) -> None:
    path = tmp_path / "x.docx"
    path.write_bytes(f"not a zip {MARKER}".encode())
    with pytest.raises(NotReadable) as e:
        docx_text(path)
    assert e.value.reason == "could not be read as a Word file"
    assert MARKER not in str(e.value)


def test_docx_without_the_document_part_is_not_readable(tmp_path: Path) -> None:
    path = tmp_path / "x.docx"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("/word/document.xml", document_xml("<w:p/>"))
        z.writestr("../word/document.xml", document_xml("<w:p/>"))
    with pytest.raises(NotReadable) as e:
        docx_text(path)
    assert e.value.reason == "could not be read as a Word file"


def test_docx_with_malformed_xml_is_not_readable(tmp_path: Path) -> None:
    path = write_docx(tmp_path / "m.docx", f"<w:document>{MARKER}".encode())
    with pytest.raises(NotReadable) as e:
        docx_text(path)
    assert e.value.reason == "could not be read as a Word file"
    assert MARKER not in str(e.value)


def test_docx_with_an_odd_compression_is_not_readable(tmp_path: Path) -> None:
    path = tmp_path / "lz.docx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_LZMA) as z:
        z.writestr("word/document.xml", document_xml("<w:p/>"))
    with pytest.raises(NotReadable) as e:
        docx_text(path)
    assert e.value.reason == "could not be read as a Word file"


def test_docx_with_too_many_entries_is_refused_before_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(readers, "DOCX_MAX_ENTRIES", 5)
    extra = {f"word/media/m{n}.bin": b"" for n in range(10)}
    path = write_docx(tmp_path / "many.docx", document_xml("<w:p/>"), **extra)
    with pytest.raises(NotReadable) as e:
        docx_text(path)
    assert e.value.reason == "too large or too complex to read"


def test_docx_with_a_zip64_directory_is_refused(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", allowZip64=True) as z:
        with z.open("word/document.xml", "w", force_zip64=True) as f:
            f.write(document_xml("<w:p/>"))
    # Point the end record at a zip64 directory, as a hostile file could to hide its size.
    data = buf.getvalue()
    end = data.rindex(b"PK\x05\x06")
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, 0, 1)
    path = tmp_path / "z64.docx"
    path.write_bytes(data[:end] + locator + data[end:])
    with pytest.raises(NotReadable) as e:
        docx_text(path)
    assert e.value.reason == "too large or too complex to read"


def test_empty_docx_is_not_readable(tmp_path: Path) -> None:
    path = tmp_path / "e.docx"
    path.write_bytes(b"")
    with pytest.raises(NotReadable) as e:
        docx_text(path)
    assert e.value.reason == "could not be read as a Word file"


def test_docx_text_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(readers, "TEXT_MAX_CHARS", 12)
    body = "<w:p><w:r><w:t>Made-up first paragraph</w:t></w:r></w:p>" * 3
    assert docx_text(write_docx(tmp_path / "c.docx", document_xml(body))) == "Made-up firs"


def test_expat_is_safe_version() -> None:
    # Python's XML security note: expat before 2.4.1 is open to "billion laughs"; the plan asks
    # for at least 2.7.2.
    major, minor, micro = pyexpat.version_info
    assert (major, minor, micro) >= (2, 7, 2), pyexpat.EXPAT_VERSION


def test_readers_never_name_the_locked_store() -> None:
    for name in ("readers.py", "_read_child.py"):
        source = (INTERPRET / name).read_text(encoding="utf-8")
        assert "/data/locked" not in source
        assert "locked_root" not in source


def test_no_file_content_rides_along_a_not_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NotReadable is raised outside every handler: no parser, zip or JSON error (whose text or
    attributes can hold part of the file) is chained to it."""
    bad_xml = write_docx(tmp_path / "m.docx", f"<w:document>{MARKER}<".encode())
    not_zip = tmp_path / "n.docx"
    not_zip.write_bytes(MARKER.encode() * 10)
    garbage = tmp_path / "g.pdf"
    garbage.write_bytes(MARKER.encode())
    errors: list[NotReadable] = []
    for call, arg in ((docx_text, bad_xml), (docx_text, not_zip), (pdf_text, garbage)):
        with pytest.raises(NotReadable) as e:
            call(arg)
        errors.append(e.value)
    fake_child(tmp_path, monkeypatch, f'print(\'{{"text": "{MARKER}\')\n')
    with pytest.raises(NotReadable) as e:
        pdf_text(garbage)
    errors.append(e.value)
    for error in errors:
        assert error.__context__ is None and error.__cause__ is None
        assert MARKER not in "".join(traceback.format_exception(error))
        assert MARKER not in repr(vars(error))


# --- review fixes: nesting, the child's environment and reach --------------------------------


@pytest.mark.parametrize("tag", ["w:p", "w:r", "a"])
def test_review_c1_deeply_nested_docx_refused_fast_and_small(tmp_path: Path, tag: str) -> None:
    """100,000 unclosed nested elements, 500 KB of XML in a few KB of zip: refused at the depth
    bound, so neither expat's open-tag stack nor ours grows (the worker has 192 MB)."""
    path = write_docx(tmp_path / "deep.docx", document_xml(f"<{tag}>" * 100_000))
    assert path.stat().st_size < 50_000
    tracemalloc.start()
    started = time.monotonic()
    try:
        with pytest.raises(NotReadable) as e:
            docx_text(path)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert e.value.reason == "too large or too complex to read"
    assert time.monotonic() - started < 2
    assert peak < 8 * 1024 * 1024, peak


def test_docx_at_a_real_depth_is_read(tmp_path: Path) -> None:
    # A table in a table in a text box: Word's real nesting is far under the bound.
    inner = "<w:p><w:r><w:t>deep</w:t></w:r></w:p>"
    for _ in range(20):
        inner = f"<w:tbl><w:tr><w:tc>{inner}</w:tc></w:tr></w:tbl>"
    assert docx_text(write_docx(tmp_path / "ok.docx", document_xml(inner))) == "deep"


def test_docx_parse_time_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_child(tmp_path, monkeypatch, "import time\ntime.sleep(60)\n")
    monkeypatch.setattr(readers, "DOCX_CHILD_SECONDS", 1)
    started = time.monotonic()
    with pytest.raises(NotReadable) as e:
        docx_text(tmp_path / "any.docx")
    assert e.value.reason == "too large or too complex to read"
    assert time.monotonic() - started < 10


def measure_worker(call: Any) -> tuple[NotReadable, int, float]:
    """Run a reader; return its NotReadable, the worker's own traced peak and the time."""
    tracemalloc.start()
    started = time.monotonic()
    try:
        with pytest.raises(NotReadable) as e:
            call()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return e.value, peak, time.monotonic() - started


def test_review_ca_one_element_with_a_million_attributes(tmp_path: Path) -> None:
    """11 MB of XML in a few KB of zip, all inside one element: in the worker this peaked at
    315 MB. In the child it hits the 96 MiB cap; the worker's own memory does not move."""
    attrs = " ".join(f'a{n}=""' for n in range(1_000_000))
    path = write_docx(tmp_path / "attrs.docx", document_xml(f"<w:p {attrs}/>"))
    del attrs
    assert path.stat().st_size < 3_000_000
    error, peak, seconds = measure_worker(lambda: docx_text(path))
    assert error.reason == "too large or too complex to read"
    assert peak < 4 * 1024 * 1024, peak
    assert seconds < 35


def test_review_ca_a_huge_tag_name(tmp_path: Path) -> None:
    """A 29 MB tag name (228 MB in the worker before): the child's cap ends it."""
    name = "w" * 29_000_000
    path = write_docx(tmp_path / "tag.docx", document_xml(f"<{name}/>"))
    del name
    error, peak, seconds = measure_worker(lambda: docx_text(path))
    assert error.reason == "too large or too complex to read"
    assert peak < 4 * 1024 * 1024, peak
    assert seconds < 35


def test_read_child_gets_no_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Review M3: nothing of the worker's environment reaches the child.
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-made-up")
    monkeypatch.setenv("CLEAR_MADE_UP_SECRET", "made-up")
    fake_child(
        tmp_path,
        monkeypatch,
        "import json, os\nprint(json.dumps({'text': json.dumps(sorted(os.environ))}))\n",
    )
    env = json.loads(docx_text(tmp_path / "any.docx"))
    assert set(env) <= {"LANG", "LC_CTYPE"}, env


@pytest.mark.parametrize("kind", ["pdf", "docx"])
def test_read_child_cannot_open_a_file_or_socket_once_the_file_is_open(
    tmp_path: Path, kind: Any
) -> None:
    """Review M3: the child runs as the worker's user, so it could read the key file. Once the
    file is open it seals itself (RLIMIT_NOFILE at its lowest free descriptor): then no file,
    the key file included, and no socket can be opened."""
    secret = tmp_path / "made_up_key_file"
    secret.write_text("sk-or-made-up", encoding="ascii")
    if kind == "pdf":
        w = PdfWriter()
        text_page(w, "Made-up text long enough to count as a typed page")
        path = write_pdf(tmp_path / "x.pdf", w)
    else:
        body = "<w:p><w:r><w:t>Made-up text in a Word file</w:t></w:r></w:p>"
        path = write_docx(tmp_path / "x.docx", document_xml(body))
    child = (INTERPRET / "_read_child.py").read_text(encoding="utf-8")
    sealed = "    resource.setrlimit(resource.RLIMIT_NOFILE, (fd, fd))\n"
    probe = (
        "    import socket\n"
        + sealed
        + "    for _try in (lambda: open("
        + repr(str(secret))
        + ").read(), lambda: socket.socket()):\n"
        "        try:\n"
        "            _try()\n"
        "            sys.stderr.write('open;')\n"
        "        except OSError:\n"
        "            sys.stderr.write('sealed;')\n"
        "    sys.stderr.flush()\n"
    )
    assert child.count(sealed) == 1
    script = tmp_path / "probe.py"
    script.write_text(child.replace(sealed, probe), encoding="utf-8")
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(script), *readers.child_command(kind, path)[3:]],
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert done.stderr.decode() == "sealed;sealed;", done.stdout
    assert json.loads(done.stdout)["text"].startswith("Made-up text")


def test_read_child_seals_before_reading() -> None:
    source = (INTERPRET / "_read_child.py").read_text(encoding="utf-8")
    assert source.index("_seal(_PDF_MODULES)") < source.index(".extract_text(")
    assert source.index("_seal(_WORD_MODULES)") < source.index("zipfile.ZipFile(f)")


def test_task_5_m2_a_word_text_cut_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(readers, "TEXT_MAX_CHARS", 40)
    para = "<w:p><w:r><w:t>made-up words for a long paragraph</w:t></w:r></w:p>"
    long = write_docx(tmp_path / "long.docx", document_xml(para * 3))
    text, cut = readers.docx_read(long)
    assert cut and len(text) == 40
    short = write_docx(tmp_path / "short.docx", document_xml(para))
    assert readers.docx_read(short) == ("made-up words for a long paragraph", False)
