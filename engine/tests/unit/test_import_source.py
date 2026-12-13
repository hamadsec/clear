"""Reading a source folder: walk, classify, select, check content, dates, links."""

import os
import struct
import zipfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from clear.config import Config
from clear.imports.source import (
    GROUPS,
    DateResult,
    NotText,
    PathIndex,
    check_content,
    front_matter_date,
    note_links,
    read_note,
    select,
    walk_source,
)
from clear.items import storable_name

HELSINKI = "Europe/Helsinki"


def make(path: Path, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def dt(s: str) -> datetime:
    return datetime.fromisoformat(s)


FILES = [
    "a.md",
    "sub/b.markdown",
    "report.pdf",
    "doc.docx",
    "old.doc",
    "pic.JPG",
    "pic2.png",
    "song.m4a",
    "readme.txt",
    "data.csv",
    "page.html",
    "script.py",
    "archive.zip",
    "NOEXT",
    ".obsidian/app.json",
    "desktop.ini",
]


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for n in FILES:
        make(tmp_path / n)
    make(tmp_path / "empty.md", b"")
    return tmp_path


def by_path(root: Path, cfg: Config | None = None) -> dict:  # type: ignore[type-arg]
    return {f.rel_path: f for f in walk_source(root, cfg or Config())}


def test_fr_14_3_every_file_gets_exactly_one_found(tree: Path) -> None:
    found = walk_source(tree, Config())
    expected = sorted([*FILES, "empty.md"])
    assert [f.rel_path for f in found] == expected
    assert all((f.kind is None) == (f.reason is not None) for f in found)
    assert all(f.size == (0 if f.rel_path == "empty.md" else 1) for f in found)


def test_d4_nothing_is_skipped_by_type(tree: Path) -> None:
    f = by_path(tree)
    for n in ("data.csv", "page.html", "script.py", "readme.txt", ".obsidian/app.json"):
        assert f[n].kind == "text"
    assert f["data.csv"].media_type == "text/csv; charset=utf-8"
    assert f["archive.zip"].kind == f["NOEXT"].kind == "file"
    assert f["NOEXT"].media_type == "application/octet-stream"
    assert f["pic.JPG"].media_type == "image/jpeg"
    assert f["a.md"].media_type == "text/markdown; charset=utf-8"
    assert f["song.m4a"].kind == "audio"
    assert f["old.doc"].media_type == "application/msword"
    assert {GROUPS[x.kind] for x in f.values() if x.kind} == {
        "notes",
        "documents",
        "photos",
        "audio",
        "other",
    }


def test_skip_reasons_are_exact(tmp_path: Path) -> None:
    make(tmp_path / "e.txt", b"")
    make(tmp_path / "big.pdf", b"x" * 2_000_000)
    make(tmp_path / "target.md")
    try:
        os.symlink(tmp_path / "target.md", tmp_path / "link.md")
        os.symlink(tmp_path, tmp_path / "dirlink", target_is_directory=True)
    except OSError, NotImplementedError:
        pytest.skip("symlinks not available")
    f = by_path(tmp_path, replace(Config(), import_max_file_mb=1))
    assert f["link.md"].reason == "a link; links are not followed"
    assert f["dirlink"].reason == "a link; links are not followed"
    assert not any(p.startswith("dirlink/") for p in f)
    assert f["e.txt"].reason == "empty file"
    assert f["big.pdf"].reason == "larger than [import] max_file_mb (1 MB)"
    assert f["target.md"].reason is None


def test_hidden_and_system_files_are_kept_and_flagged(tree: Path) -> None:
    make(tree / "Thumbs.db")
    f = by_path(tree)
    assert f[".obsidian/app.json"].attention == "hidden (.obsidian)"
    assert f["desktop.ini"].attention == "a system file"
    assert f["Thumbs.db"].attention == "a system file"
    assert f["a.md"].attention is None
    assert f[".obsidian/app.json"].kind == "text"


def test_d3_select_by_group(tree: Path) -> None:
    found = walk_source(tree, Config())
    picked = select(found, frozenset({"notes"}))
    assert {f.rel_path for f in picked if f.kind} == {"a.md", "sub/b.markdown"}
    assert [f.rel_path for f in picked] == [f.rel_path for f in found]
    for f in picked:
        if f.kind is None and f.rel_path != "empty.md":
            assert f.reason is not None
            assert f.reason.startswith("not selected for this batch (")
    empty = next(f for f in picked if f.rel_path == "empty.md")
    assert empty.reason == "empty file"
    pdf = next(f for f in picked if f.rel_path == "report.pdf")
    assert pdf.reason == "not selected for this batch (documents)"


def test_non_ascii_and_spaced_names_are_kept(tmp_path: Path) -> None:
    names = {"Kesä 2026/lasku ä ö å.pdf", "اردو نوٹ.md", "a b/c d.md"}
    for n in names:
        make(tmp_path / n)
    assert set(by_path(tmp_path)) == names


def test_f10_name_that_is_not_text_is_kept_and_bindable(tmp_path: Path) -> None:
    bad = os.fsdecode(b"caf\xe9.md")
    try:
        make(tmp_path / bad)
    except OSError, UnicodeError:
        pytest.skip("file system refuses non-UTF-8 names")
    (found,) = walk_source(tmp_path, Config())
    assert found.rel_path == storable_name(bad) == "caf\\xe9.md"
    assert found.kind is None
    assert found.reason == "the file name is not valid text"
    found.rel_path.encode("utf-8")  # can be bound into SQLite


def test_fr_8_1_note_round_trips_byte_for_byte(tmp_path: Path) -> None:
    raw = b"\xef\xbb\xbf---\r\ndate: 2026-03-01\r\n---\r\nLasku 12,50 \xe2\x82\xac\r\n\t \r\n"
    make(tmp_path / "n.md", raw)
    assert read_note(tmp_path / "n.md").encode("utf-8") == raw


def test_not_utf8_is_refused(tmp_path: Path) -> None:
    make(tmp_path / "n.md", b"caf\xe9")
    with pytest.raises(NotText):
        read_note(tmp_path / "n.md")


def test_f9_text_over_one_mib_is_flagged_and_never_read_whole(tmp_path: Path) -> None:
    make(tmp_path / "big.csv", b"a,b\n" * 300_000)
    make(tmp_path / "ok.md", b"x" * 1_048_576)
    make(tmp_path / "big.md", b"x" * 1_048_577)
    f = by_path(tmp_path)
    note = "over 1 MiB; kept as a file, not as text"
    assert f["big.csv"].attention == note and f["big.csv"].kind == "text"
    assert f["big.csv"].media_type == "text/csv; charset=utf-8"
    assert f["big.md"].attention == note
    assert f["ok.md"].attention is None
    assert len(read_note(tmp_path / "ok.md")) == 1_048_576
    with pytest.raises(NotText, match="1 MiB"):
        read_note(tmp_path / "big.md")


def test_f12_source_read_errors_are_not_swallowed(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        check_content(tmp_path / "gone.pdf", "document", "application/pdf")
    with pytest.raises(FileNotFoundError):
        read_note(tmp_path / "gone.md")


def test_check_content_catches_a_fake_pdf(tmp_path: Path) -> None:
    make(tmp_path / "x.pdf", b"hello")
    reason = check_content(tmp_path / "x.pdf", "document", "application/pdf")
    assert reason == "the name says .pdf but the content is not a PDF"


def docx_bytes(tmp_path: Path, member: str = "word/document.xml") -> bytes:
    p = tmp_path / "t.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr(member, "<x/>")
    return p.read_bytes()


def test_check_content_accepts_each_real_type(tmp_path: Path) -> None:

    def ftyp(brand: bytes) -> bytes:
        return struct.pack(">I", 24) + b"ftyp" + brand + b"\0" * 12

    samples = {
        "a.pdf": b"junk %PDF-1.7 body",
        "a.docx": docx_bytes(tmp_path),
        "a.doc": bytes.fromhex("D0CF11E0A1B11AE1") + b"x",
        "a.jpg": b"\xff\xd8\xff\xe0x",
        "a.jpeg": b"\xff\xd8\xff\xe0x",
        "a.png": b"\x89PNG\r\n\x1a\nx",
        "a.gif": b"GIF89a",
        "b.gif": b"GIF87a",
        "a.webp": b"RIFF\0\0\0\0WEBPx",
        "a.tif": b"II*\0x",
        "a.tiff": b"MM\0*x",
        "a.heic": ftyp(b"heic"),
        "a.heif": ftyp(b"mif1"),
        "a.m4a": ftyp(b"M4A "),
        "a.mp3": b"ID3\x04",
        "b.mp3": b"\xff\xfbx",
        "a.wav": b"RIFF\0\0\0\0WAVEx",
        "a.ogg": b"OggSx",
        "a.opus": b"OggSx",
        "a.txt": b"anything",
        "a.xyz": b"anything",
        "a.PDF": b"%PDF-",
    }
    for name, data in samples.items():
        make(tmp_path / name, data)
    f = by_path(tmp_path)
    for name in samples:
        got = f[name]
        assert got.kind and got.media_type
        assert check_content(tmp_path / name, got.kind, got.media_type) is None, name


def test_check_content_rejects_wrong_content(tmp_path: Path) -> None:
    make(tmp_path / "a.pdf", b"\0" * 1100 + b"%PDF-")  # beyond the first 1024 bytes
    make(tmp_path / "a.docx", docx_bytes(tmp_path, "other.xml"))
    make(tmp_path / "b.docx", b"not a zip")
    make(tmp_path / "a.png", b"GIF89a")
    make(tmp_path / "a.heic", struct.pack(">I", 24) + b"ftyp" + b"qt  " + b"\0" * 12)
    make(tmp_path / "a.mp3", b"\xff\x00")
    f = by_path(tmp_path)
    for name in ("a.pdf", "a.docx", "b.docx", "a.png", "a.heic", "a.mp3"):
        r = check_content(tmp_path / name, f[name].kind, f[name].media_type)
        assert r is not None and r.startswith(f"the name says .{name.split('.')[1]} but"), name


def test_dr_3_front_matter_date() -> None:
    got = front_matter_date("---\ndate: 2026-03-01\n---\nx", ("date",), HELSINKI)
    assert got.when == dt("2026-02-28T22:00:00+00:00") and got.problem is None
    assert got.when is not None and got.when.utcoffset() is not None
    got = front_matter_date("---\nCreated: '2026-03-01T09:00Z'\n---\n", ("date", "created"), "UTC")
    assert got.when == dt("2026-03-01T09:00:00+00:00")
    assert front_matter_date("no front matter", ("date",), "UTC") == DateResult(None, None)
    bad = front_matter_date("---\ndate: soon\n---\n", ("date",), "UTC")
    assert bad.when is None and bad.problem == "front matter date is not a date: soon"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("\ufeff---\r\ndate: 2026-03-01T10:30:15+02:00\r\n---\r\n", "2026-03-01T08:30:15+00:00"),
        ('---\ndate: "2026-03-01 10:30"\n---\n', "2026-03-01T08:30:00+00:00"),  # Helsinki, EET
        ("---\ntitle: t\ndate: 2026-03-01T10:30\n...\nbody", "2026-03-01T08:30:00+00:00"),
    ],
)
def test_front_matter_forms(text: str, expected: str) -> None:
    assert front_matter_date(text, ("date",), HELSINKI).when == dt(expected)


@pytest.mark.parametrize(
    "text",
    [
        "x\n---\ndate: 2026-03-01\n---\n",  # does not start with ---
        "---\ndate: 2026-03-01\nno closing line",
        "---\ntitle: t\n---\n",
    ],
)
def test_front_matter_not_recognised(text: str) -> None:
    assert front_matter_date(text, ("date",), "UTC") == DateResult(None, None)


def test_front_matter_bad_date_value_is_cut_to_40() -> None:
    r = front_matter_date("---\ndate: 2026-13-45\n---\n", ("date",), "UTC")
    assert r.problem == "front matter date is not a date: 2026-13-45"
    long = front_matter_date("---\ndate: " + "z" * 60 + "\n---\n", ("date",), "UTC")
    assert long.problem == "front matter date is not a date: " + "z" * 40


def test_links_found_and_urls_dropped() -> None:
    text = "![](img/a%20b.png) [[doc.pdf|the doc]] [x](https://e.x) [[Other note]]"
    assert note_links(text) == ["img/a b.png", "doc.pdf", "Other note"]


def test_links_forms() -> None:
    text = (
        '[a](<my file.pdf>) [b](x.pdf#page=2) [c](y.png "Title") ![[pic.png]] [[n#Heading]] '
        "[m](mailto:a@b.c) [[#only]] [[note.md#h|alias]]"
    )
    assert note_links(text) == ["my file.pdf", "x.pdf", "y.png", "pic.png", "n", "note.md"]


def test_resolve_relative_then_by_name_then_case() -> None:
    idx = PathIndex.build(
        ["a/note.md", "a/img/p.png", "img/q.png", "z/deep/dd/p.png", "z/p.png", "Kesä/Ä.pdf"]
    )
    assert idx.resolve("img/p.png", "a/note.md") == "a/img/p.png"  # beside the note
    assert idx.resolve("img/q.png", "a/note.md") == "img/q.png"  # then the root
    assert idx.resolve("../img/q.png", "a/note.md") == "img/q.png"
    assert idx.resolve("p.png", "x/n.md") == "z/p.png"  # by name, shortest path
    assert idx.resolve("IMG/P.PNG", "a/note.md") == "a/img/p.png"  # ignoring case
    assert idx.resolve("kesa\u0308/a\u0308.pdf", "n.md") == "Kesä/Ä.pdf"  # NFC and case
    assert idx.resolve("Kesa\u0308/A\u0308.pdf", "n.md") == "Kesä/Ä.pdf"  # NFC
    assert idx.resolve("missing.png", "n.md") is None
    assert idx.resolve("sub/p.png", "n.md") is None  # a folder part: no search by name
    assert idx.resolve("Other note", "n.md") is None  # no extension: a note link


def test_resolve_ties_go_to_the_first_in_sorted_order() -> None:
    idx = PathIndex.build(["b/x.png", "a/x.png", "c/dd/x.png"])
    assert idx.resolve("x.png", "n.md") == "a/x.png"


def test_resolve_never_leaves_the_root() -> None:
    idx = PathIndex.build(["a/note.md", "passwd", "etc/passwd"])
    assert idx.resolve("../../etc/passwd", "a/note.md") is None
    assert idx.resolve("../passwd.x", "n.md") is None
    assert idx.resolve("/etc/passwd.bin", "n.md") is None


def test_one_unreadable_folder_does_not_stop_the_walk(tmp_path: Path) -> None:
    make(tmp_path / "ok.md")
    make(tmp_path / "locked" / "inner.md")
    (tmp_path / "locked").chmod(0)
    try:
        if os.access(tmp_path / "locked", os.R_OK):
            pytest.skip("running with rights that ignore permissions")
        f = by_path(tmp_path)
    finally:
        (tmp_path / "locked").chmod(0o700)
    assert f["ok.md"].kind == "note"
    assert f["locked"].kind is None
    assert f["locked"].reason is not None and "locked" in f["locked"].reason
    assert "PermissionError" in f["locked"].reason


def test_a_pathological_link_line_is_scanned_fast() -> None:
    import time

    for line in ("[x](" + "<a>" * 3000, "[x](" + "<" * 5000, "[[" * 3000, "[a](" * 3000):
        start = time.monotonic()
        note_links(line)
        assert time.monotonic() - start < 5.0


def test_link_scan_is_bounded_on_every_input() -> None:
    import time

    size = 1024 * 1024
    generators = {
        "open": "[a](",
        "wiki": "[[",
        "bracket": "[a",
        "angle": "[a](<",
        "angled": "[a](<b>",
        "spaces": "[a](x" + " " * 2000 + "y",
        "one long run of spaces": "[a](x" + " " * size + "y)",
        "quotes": "[a](x \" ' \" ' ",
        "backslashes": "[a](" + "\\" * 1000,
        "parens": "[a](" + "(" * 1000,
        "close parens": "[a](" + ")" * 1000,
        "long wiki": "[[" + "a" * size + "]]",
    }
    for name, unit in generators.items():
        line = (unit * (size // len(unit) + 1))[:size]
        start = time.monotonic()
        note_links(line)
        assert time.monotonic() - start < 5.0, name


def test_title_is_stripped_without_touching_other_quotes() -> None:
    assert note_links("[a](x.png 'T t') [b](it's.png) [c](y.png  \"T\" )") == [
        "x.png",
        "it's.png",
        "y.png",
    ]


def test_a_target_over_the_cap_is_not_a_link() -> None:
    assert note_links("[a](" + "x" * 2048 + ")") != []
    assert note_links("[a](" + "x" * 2049 + ")") == []
    assert note_links("[[" + "x" * 2049 + "]]") == []


def test_front_matter_is_bounded_on_every_input() -> None:
    import time

    size = 1024 * 1024
    lines = {
        "space run, no colon": "a" + " " * size + "b",
        "space run after colon": "a: x" + " " * size + "y",
        "space run before colon": "a" + " " * size + ": 2026-03-01",
        "no colon": "a" * size,
        "many colons": ":a" * (size // 2),
        "colon then colons": "date:" + ":" * size,
        "tabs and hashes": "a\t#" * (size // 3),
    }
    for name, line in lines.items():
        for text in (
            "---\n" + line + "\n---\n",  # one huge line inside the block
            "---\n" + line + "\ndate: 2026-03-01\n---\n",
            "---\n" + line,  # never closed
            "---\n" + (line[:4000] + "\n") * (size // 4001) + "---\n",  # many long lines
        ):
            start = time.monotonic()
            front_matter_date(text, ("date", "created"), "UTC")
            assert time.monotonic() - start < 5.0, name


def test_front_matter_must_close_within_the_cap() -> None:
    from clear.imports.source import FRONT_MATTER_MAX_CHARS as CAP

    pad = "x: " + "y" * (CAP - 40) + "\n"
    inside = "---\n" + pad + "date: 2026-03-01\n---\n"
    assert len(inside) <= CAP
    assert front_matter_date(inside, ("date",), "UTC").when == dt("2026-03-01T00:00:00+00:00")
    outside = "---\n" + pad + "pad: " + "z" * 100 + "\ndate: 2026-03-01\n---\n"
    assert len(outside) > CAP
    assert front_matter_date(outside, ("date",), "UTC") == DateResult(None, None)
    # a closing line cut by the cap ("----..." read as "---") does not count
    cut = "---\ndate: 2026-03-01\n" + "a" * (CAP - 25) + "\n" + "-" * 50 + "\n"
    assert front_matter_date(cut, ("date",), "UTC") == DateResult(None, None)


def test_key_lines_split_at_the_first_colon() -> None:
    text = "---\n# date: 2026-01-01\n date: 2026-01-02\nDate  :  ' 2026-03-01 '  \n---\n"
    assert front_matter_date(text, ("date",), "UTC").when == dt("2026-03-01T00:00:00+00:00")
    t = "---\ndate: 2026-03-01T10:30:00+02:00 \n---\n"
    assert front_matter_date(t, ("date",), "UTC").when == dt("2026-03-01T08:30:00+00:00")
