"""An item's tidy title and preview (release 0.4.3): a display layer, computed, never stored.

Code only, no model call. The original stays exactly as stored (FR-3.2, FR-8.1); this module
reads it and returns short plain strings for a list row. Nothing here is ever rendered as HTML.
"""

import html
import re
from dataclasses import dataclass
from typing import Literal

TITLE_CHARS = 80
PREVIEW_CHARS = 140

_KIND_WORDS = {"text": "Note", "image": "Photo", "audio": "Voice note"}

# Text an owner writes: formatted as markdown. Anything else held as text (CSV, HTML, a script)
# is external data, named by its file and never formatted.
_NOTE_TYPES = ("text/markdown", "text/x-markdown", "text/plain", "")

_FRONT = re.compile(r"\A﻿?---[ \t]*\r?\n(.*?)\r?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|\Z)", re.S)
_FENCE = re.compile(r"^\s{0,3}(```|~~~)")
_HEADING = re.compile(r"^\s{0,3}(?:>\s*)*#{1,6}(?:\s|$)")

_PREFIX = [
    re.compile(r"^\s*>\s?"),  # quote
    re.compile(r"^\s*#{1,6}(?:\s+|$)"),  # heading
    re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s+"),  # list bullet or number
    re.compile(r"^\s*\[[ xX/\-]\]\s+"),  # checkbox
    re.compile(r"^\s*\[![^\]]*\][+-]?\s*"),  # callout marker
]
_INLINE: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"<(script|style)\b.*?</\1\s*>", re.S | re.I), " "),
    (re.compile(r"<!--.*?-->", re.S), " "),
    (re.compile(r"<(https?://[^>\s]+)>"), r"\1"),
    (re.compile(r"</?[A-Za-z][^<>]*>"), " "),
    (re.compile(r"!\[\[[^\]]*\]\]"), " "),
    (re.compile(r"!\[[^\]]*\]\([^)]*\)"), " "),
    (re.compile(r"\[\[[^\]|]*\|([^\]]*)\]\]"), r"\1"),
    (re.compile(r"\[\[([^\]#|]*)#([^\]|]*)\]\]"), r"\1 › \2"),
    (re.compile(r"\[\[([^\]]*)\]\]"), r"\1"),
    (re.compile(r"\[([^\]]*)\]\([^)]*\)"), r"\1"),
    (re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1"), r"\2"),
    (re.compile(r"~~(?=\S)(.+?)(?<=\S)~~"), r"\1"),
    (re.compile(r"==(?=\S)(.+?)(?<=\S)=="), r"\1"),
    (re.compile(r"(?<![\w*\\])\*(?=\S)([^*]+?)(?<=\S)\*(?![\w*])"), r"\1"),
    (re.compile(r"(?<![\w\\])_(?=\S)([^_]+?)(?<=\S)_(?!\w)"), r"\1"),
    (re.compile(r"(`+)(.+?)\1"), r"\2"),
    (re.compile(r"\\([\\`*_{}\[\]()#+\-.!|>~=<])"), r"\1"),
]
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class Display:
    title: str
    preview: str | None


def _cut(s: str, n: int) -> str:
    """At most n characters, cut at a word boundary with "…" when it is longer."""
    if len(s) <= n:
        return s
    head = s[: n - 1]
    space = head.rfind(" ")
    if space >= n // 2:
        head = head[:space]
    return head.rstrip(" ,;:-–—") + "…"


def clean_line(line: str) -> str:
    """One line with its markdown symbols taken away and its spaces collapsed."""
    s = line.lstrip("﻿")
    if "|" in s and s.strip().startswith("|"):
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", s.strip().strip("|"))]
        s = " · ".join(c for c in cells if c)
    changed = True
    while changed:
        changed = False
        for p in _PREFIX:
            t = p.sub("", s, count=1)
            if t != s:
                s, changed = t, True
    s = re.sub(r"\s#+\s*$", "", s)  # a closing run of #s on a heading
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.I)
    for p, r in _INLINE:
        s = p.sub(r, s)
    return _SPACE.sub(" ", html.unescape(s)).strip()


def _meaningful(s: str) -> bool:
    return any(ch.isalnum() for ch in s)


def _front(text: str) -> tuple[str | None, str]:
    """(front-matter title, body): the front matter skipped, its `title:` if it has one."""
    m = _FRONT.match(text)
    if m is None:
        return None, text.lstrip("﻿")
    found = re.search(r"(?m)^title\s*:[ \t]*(.*?)\s*$", m.group(1))
    t = None
    if found:
        v = found.group(1)
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        t = clean_line(v) or None
    return t, text[m.end() :]


_Line = tuple[Literal["heading", "line", "code"], str]


def _lines(body: str) -> list[_Line]:
    """(what it is, cleaned text) for each line with a letter or digit in it: rules, table
    separators, bare embeds and fence lines are skipped."""
    out: list[_Line] = []
    fence: str | None = None
    for raw in body.splitlines():
        f = _FENCE.match(raw)
        if f:
            fence = None if fence == f.group(1) else (fence or f.group(1))
            continue
        if fence is not None:
            code = _SPACE.sub(" ", raw).strip()
            if _meaningful(code):
                out.append(("code", code))
            continue
        clean = clean_line(raw)
        if _meaningful(clean):
            out.append(("heading" if _HEADING.match(raw) else "line", clean))
    return out


def _preview(parts: list[str]) -> str | None:
    joined = " ".join(parts).strip()
    return _cut(joined, PREVIEW_CHARS) if joined else None


def _file_title(name: str | None) -> str | None:
    if not name:
        return None
    stem = name.rsplit("/", 1)[-1]
    if "." in stem.strip(".") and not stem.startswith("."):
        stem = stem.rsplit(".", 1)[0]
    words = _SPACE.sub(" ", re.sub(r"[_.\-]+", " ", stem)).strip()
    return _cut(words, TITLE_CHARS) if _meaningful(words) else None


def _is_note(media_type: str) -> bool:
    return media_type.split(";", 1)[0].strip().lower() in _NOTE_TYPES


def _from_text(text: str) -> tuple[str | None, str | None]:
    """A note's (title, preview) from its own words; (None, None) when it has none."""
    fm_title, body = _front(text)
    lines = _lines(body)
    if fm_title is not None:
        return _cut(fm_title, TITLE_CHARS), _preview([t for _, t in lines])
    if not lines:
        return None, None
    # The first heading; else the first line outside a code block; else the first code line.
    at = next((n for n, (k, _) in enumerate(lines) if k == "heading"), None)
    if at is None:
        at = next((n for n, (k, _) in enumerate(lines) if k == "line"), 0)
    return _cut(lines[at][1], TITLE_CHARS), _preview([t for _, t in lines[at + 1 :]])


def _html_words(text: str) -> str | None:
    s = re.sub(r"<(script|style)\b.*?</\1\s*>", " ", text, flags=re.S | re.I)
    s = re.sub(r"<!--.*?-->|<[^<>]*>", " ", s, flags=re.S)
    return _preview([_SPACE.sub(" ", html.unescape(s))])


def display(
    text: str | None,
    *,
    media_type: str,
    form: str,
    file_name: str | None = None,
    reading: str | None = None,
) -> Display:
    """The title and preview a list row shows.

    A note: its front-matter title, else its first heading, else its first meaningful line;
    then the file it was imported from; then the kind word. External data held as text (CSV,
    HTML, a script) is named by its file. A photo is named by what was read from it; another
    file by its name, then by its reading. The preview is the cleaned text after the title."""
    kind = _KIND_WORDS.get(form, "File")
    named = _file_title(file_name)
    if text is not None:
        if not _is_note(media_type):
            main = media_type.split(";", 1)[0].strip().lower()
            preview = _html_words(text) if main == "text/html" else None
            if named is not None:
                return Display(named, preview)
        t, p = _from_text(text)
        if t is not None:
            return Display(t, p)
        return Display(named or kind, None)
    t, p = _from_text(reading) if reading else (None, None)
    if form == "image" and t is not None:
        return Display(t, p)
    if named is not None:
        whole = _preview([x for _, x in _lines(reading)]) if reading else None
        return Display(named, whole)
    if t is not None:
        return Display(t, p)
    return Display(kind, None)


def display_title(
    text: str | None,
    *,
    media_type: str,
    form: str,
    file_name: str | None = None,
    reading: str | None = None,
) -> str:
    """What a list row calls the item (see `display`)."""
    return display(
        text, media_type=media_type, form=form, file_name=file_name, reading=reading
    ).title
