"""The tidy title and preview of an item (release 0.4.3): display only, computed, never stored.

Every sample is made up (FR-21.10). The shapes follow the counts-only survey of step 0: front
matter, headings, lists, checkboxes, wiki links, embeds, callouts, tables, raw HTML, long single
lines, leading dates, CSV, HTML and script files, and readings of photos, PDFs and recordings.
"""

import pytest

from clear.tidy import PREVIEW_CHARS, TITLE_CHARS, Display, clean_line, display, display_title

MD = "text/markdown; charset=utf-8"
PLAIN = "text/plain; charset=utf-8"


def title(text: str | None, **kw: object) -> str:
    return display_title(text, **{"media_type": MD, "form": "text", **kw})  # type: ignore[arg-type]


def tidy(text: str | None, **kw: object) -> Display:
    return display(text, **{"media_type": MD, "form": "text", **kw})  # type: ignore[arg-type]


# --- clean_line: the markdown symbols go, the words stay -----------------------------------


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("# Made-up heading #", "Made-up heading"),
        ("### Third level", "Third level"),
        ("> quoted words", "quoted words"),
        ("> > nested quote", "nested quote"),
        ("- a bullet", "a bullet"),
        ("* star bullet", "star bullet"),
        ("+ plus bullet", "plus bullet"),
        ("12. numbered step", "numbered step"),
        ("- [ ] open task", "open task"),
        ("- [x] done task", "done task"),
        ("**bold** and *italic* and _under_", "bold and italic and under"),
        ("__strong__ ~~gone~~ ==marked==", "strong gone marked"),
        ("snake_case_word stays", "snake_case_word stays"),
        ("2 * 3 * 4", "2 * 3 * 4"),
        ("see [[Made-up Page]] now", "see Made-up Page now"),
        ("see [[Made-up Page|the page]] now", "see the page now"),
        ("see [[Made-up Page#Part]] now", "see Made-up Page › Part now"),
        ("a picture ![[made-up.jpg]] here", "a picture here"),
        ("a picture ![alt](pics/made-up.png) here", "a picture here"),
        ("read [the guide](https://example.org/guide) first", "read the guide first"),
        ("visit <https://example.org>", "visit https://example.org"),
        ("`code span` stays", "code span stays"),
        ("> [!note] Made-up callout", "Made-up callout"),
        ("> [!tip]- Folded callout", "Folded callout"),
        ("line<br>break", "line break"),
        ("<b>bold</b> <script>alert(1)</script>text", "bold text"),
        ("Tom &amp; Jerry", "Tom & Jerry"),
        (r"escaped \*stars\* stay", "escaped *stars* stay"),
        ("| cell one | cell two |", "cell one · cell two"),
        ("  lots    of\tspace  ", "lots of space"),
        ("﻿# With a byte order mark", "With a byte order mark"),
    ],
)
def test_clean_line_strips_markdown_symbols(raw: str, clean: str) -> None:
    assert clean_line(raw) == clean


# --- display_title ---------------------------------------------------------------------------


def test_front_matter_is_skipped_and_its_title_wins() -> None:
    text = '---\ntitle: "Made-up Front Title"\ndate: 2026-05-01\n---\n# Heading below\nbody'
    assert title(text) == "Made-up Front Title"
    no_title = "---\ndate: 2026-05-01\ntags:\n  - one\n  - two\n---\n\n# Made-up heading\nbody"
    assert title(no_title) == "Made-up heading"


def test_front_matter_title_with_single_quotes_and_empty_title() -> None:
    assert title("---\ntitle: 'Single quoted'\n---\nbody line") == "Single quoted"
    assert title("---\ntitle:\n---\nMade-up body line") == "Made-up body line"


def test_an_unclosed_front_matter_is_ordinary_text() -> None:
    assert title("---\nMade-up words after a rule") == "Made-up words after a rule"


def test_the_first_heading_wins_over_an_earlier_line() -> None:
    assert title("an opening line\n\n## Made-up Section\nmore") == "Made-up Section"


def test_otherwise_the_first_meaningful_line() -> None:
    text = "\n\n---\n![[made-up.jpg]]\n- [ ] Buy made-up bread\n- [ ] milk"
    assert title(text, media_type=PLAIN) == "Buy made-up bread"


def test_a_heading_inside_a_code_block_is_not_a_title() -> None:
    assert title("```\n# not a heading\n```\nMade-up real line") == "Made-up real line"


def test_a_leading_date_is_kept() -> None:
    assert title("# 2026-05-01 Made-up meeting") == "2026-05-01 Made-up meeting"
    assert title("14:05 made-up call with the plumber") == "14:05 made-up call with the plumber"


def test_long_titles_cut_at_a_word_boundary_with_an_ellipsis() -> None:
    words = "made-up " * 30
    got = title(words)
    assert len(got) <= TITLE_CHARS and got.endswith("…")
    assert got[:-1] == got[:-1].rstrip() and not got[:-1].endswith("made-")
    assert title("a" * 200) == "a" * (TITLE_CHARS - 1) + "…"


def test_a_very_long_single_line_is_cut() -> None:
    line = ("Made-up sentence that goes on. " * 40).strip()
    got = title(line, media_type=PLAIN)
    assert len(got) <= TITLE_CHARS and got.endswith("…")


def test_finnish_title() -> None:
    assert title("# Kesämökin **korjaus**lista\n- [ ] Öljyä") == "Kesämökin korjauslista"


def test_urdu_title_rtl_is_kept_and_cut_on_a_word() -> None:
    assert title("# میرا **خیالی** نوٹ\nمتن") == "میرا خیالی نوٹ"
    long = " ".join(["خیالی"] * 40)
    got = title(long)
    assert got.endswith("…") and len(got) <= TITLE_CHARS
    assert got[:-1].split(" ")[-1] == "خیالی"


def test_import_file_name_when_the_text_gives_nothing() -> None:
    assert title("![[made-up.jpg]]\n---\n", file_name="made-up_trip-notes.v2.md") == (
        "made up trip notes v2"
    )


def test_a_heading_beats_the_import_file_name() -> None:
    assert title("# Made-up Heading\nbody", file_name="other-name.md") == "Made-up Heading"


@pytest.mark.parametrize(
    ("media", "text", "name"),
    [
        ("text/csv; charset=utf-8", "date,amount,who\n2026-01-01,12,x\n", "made-up_budget.csv"),
        ("text/html; charset=utf-8", "<html><body><p>Hi</p></body></html>", "made-up-page.html"),
        ("text/x-python; charset=utf-8", "import os\nprint(1)\n", "made_up_script.py"),
    ],
)
def test_external_data_is_named_by_its_file(media: str, text: str, name: str) -> None:
    got = tidy(text, media_type=media, file_name=name)
    assert got.title == name.rsplit(".", 1)[0].replace("_", " ").replace("-", " ")


def test_a_csv_or_script_has_no_preview_and_html_previews_its_words() -> None:
    csv = tidy("a,b\n1,2\n", media_type="text/csv", file_name="made-up.csv")
    assert csv.preview is None
    page = "<html><head><style>p{}</style></head><body><h1>Hi</h1><p>Made-up words</p></body>"
    html = tidy(page, media_type="text/html", file_name="made-up.html")
    assert html.preview == "Hi Made-up words"


def test_a_photo_uses_its_reading() -> None:
    got = tidy(
        None, form="image", media_type="image/jpeg", reading="\n**Made-up Receipt**\nMilk 2,00\n"
    )
    assert got.title == "Made-up Receipt"
    assert got.preview == "Milk 2,00"


def test_an_imported_photo_prefers_its_reading_to_a_camera_name() -> None:
    got = tidy(
        None,
        form="image",
        media_type="image/jpeg",
        reading="Made-up sign",
        file_name="IMG_0001.jpg",
    )
    assert got.title == "Made-up sign"


def test_an_imported_document_uses_its_file_name_and_previews_its_reading() -> None:
    got = tidy(
        None,
        form="document",
        media_type="application/pdf",
        reading="Made-up letter head\n\nDear owner, made-up words.",
        file_name="made-up letter.pdf",
    )
    assert got.title == "made up letter"
    assert got.preview == "Made-up letter head Dear owner, made-up words."


def test_otherwise_the_kind_word() -> None:
    assert tidy(None, form="image", media_type="image/jpeg").title == "Photo"
    assert tidy(None, form="audio", media_type="audio/webm").title == "Voice note"
    assert tidy(None, form="document", media_type="application/pdf").title == "File"
    assert tidy(None, form="file", media_type="application/zip").title == "File"
    assert tidy("   \n\n", media_type=PLAIN).title == "Note"
    assert tidy("   ", media_type=PLAIN).preview is None


def test_a_voice_note_with_a_transcript() -> None:
    got = tidy(None, form="audio", media_type="audio/webm", reading="Made-up words spoken aloud.")
    assert got.title == "Made-up words spoken aloud."
    assert got.preview is None


# --- preview -----------------------------------------------------------------------------------


def test_preview_is_the_cleaned_body_after_the_title_line() -> None:
    text = "---\nauthor: x\n---\n# Made-up Title\n\n- [ ] first **task**\n- [x] [[Second]] task\n"
    got = tidy(text)
    assert got.title == "Made-up Title"
    assert got.preview == "first task Second task"


def test_preview_after_a_front_matter_title_keeps_the_heading() -> None:
    got = tidy("---\ntitle: Front\n---\n# Made-up heading\nbody words")
    assert got.preview == "Made-up heading body words"


def test_preview_is_cut_at_a_word_with_an_ellipsis() -> None:
    got = tidy("# T\n" + "made-up words " * 40)
    assert got.preview is not None
    assert len(got.preview) <= PREVIEW_CHARS and got.preview.endswith("…")


def test_preview_skips_rules_tables_separators_fences_and_embeds() -> None:
    text = "# T\n---\n| a | b |\n|---|:-:|\n| 1 | 2 |\n```\ncode line\n```\n![[x.png]]\nend"
    assert tidy(text).preview == "a · b 1 · 2 code line end"


def test_no_preview_when_nothing_follows_the_title() -> None:
    assert tidy("# Only a title\n\n").preview is None


def test_urdu_and_finnish_previews() -> None:
    assert tidy("# عنوان\nیہ **خیالی** متن ہے").preview == "یہ خیالی متن ہے"
    assert tidy("# Otsikko\nTämä on _keksitty_ teksti").preview == "Tämä on keksitty teksti"


# --- review of 0.4.3 (I3 and Minors) -----------------------------------------------------------


def _quick(label: str, limit: float, **kw: object) -> Display:
    import time

    a = time.perf_counter()
    got = tidy(**kw)  # type: ignore[arg-type]
    took = time.perf_counter() - a
    assert took < limit, f"{label} took {took:.2f} s"
    return got


@pytest.mark.parametrize(
    ("label", "text", "media"),
    [
        ("strong", "**a " * 25_000, MD),
        ("code", "``a " * 25_000, MD),
        ("strike", "~~a " * 25_000, MD),
        ("highlight", "==a " * 25_000, MD),
        ("script in markdown", "<script " * 12_500, MD),
        ("brackets", "[a](" * 25_000, MD),
        ("script in html", "<script " * 12_500, "text/html"),
        ("comment in html", "<!--" * 25_000, "text/html"),
    ],
)
def test_i3_a_hostile_100_kb_line_is_tidied_in_bounded_time(
    label: str, text: str, media: str
) -> None:
    got = _quick(label, 1.0, text=text, media_type=media, file_name="made-up.html")
    assert len(got.title) <= TITLE_CHARS


def test_i3_a_5_mb_note_is_tidied_in_bounded_time() -> None:
    text = "# Made-up head\n" + "Some **bold** text [l](https://x.example) here\n" * 130_000
    got = _quick("5 MB", 1.0, text=text)
    assert got.title == "Made-up head"
    assert got.preview is not None and got.preview.startswith("Some bold text l here")


def test_i3_a_heading_deep_in_a_long_note_is_still_the_title() -> None:
    text = "first line\n" + "filler words\n" * 50_000 + "## Made-up late heading\nafter it"
    got = _quick("late heading", 1.0, text=text)
    assert (got.title, got.preview) == ("Made-up late heading", "after it")


def test_minor_3_control_and_bidi_override_characters_are_dropped() -> None:
    assert clean_line("\x00\x01\x02abc\x7f") == "abc"
    assert clean_line("\u202egnp.exe\u202c made-up") == "gnp.exe made-up"
    assert clean_line("a\u200db\u200cc") == "a\u200db\u200cc"  # ZWJ and ZWNJ stay


def test_minor_4_an_emoji_only_note_keeps_its_emoji_as_title() -> None:
    assert title("👨‍👩‍👧 🎉", media_type=PLAIN) == "👨‍👩‍👧 🎉"


def test_minor_10_html_without_a_file_name_is_titled_from_its_title_tag() -> None:
    page = "<html><title>Made-up T</title><body><p>Hello</p><script>x()</script></body>"
    got = tidy(page, media_type="text/html")
    assert (got.title, got.preview) == ("Made-up T", "Hello")


def test_i1_a_rule_a_line_and_a_rule_is_not_front_matter() -> None:
    got = tidy("---\nImportant made-up words here\n---\nbody")
    assert (got.title, got.preview) == ("Important made-up words here", "body")
    assert title("---\npäivä: maanantai\n---\nMade-up body") == "Made-up body"


@pytest.mark.parametrize("entity", ["&#x202e;", "&#8238;", "&#x2066;", "&#X202E;"])
def test_r2_bidi_override_from_an_entity_is_stripped(entity: str) -> None:
    """R2: an override decoded from an HTML entity is stripped too, in a heading, a
    front-matter title and an HTML page's title."""
    assert clean_line(f"# Made-up {entity}gnp.exe") == "Made-up gnp.exe"
    assert title(f"# Made-up {entity}gnp.exe\nbody") == "Made-up gnp.exe"
    assert title(f"---\ntitle: Made-up {entity}gnp.exe\n---\nbody") == "Made-up gnp.exe"
    page = f"<html><title>Made-up {entity}gnp.exe</title><body><p>Hi</p></body>"
    assert tidy(page, media_type="text/html").title == "Made-up gnp.exe"
