"""An item's tidy title and preview (release 0.4.3): a display layer, computed, never stored.

Code only, no model call. The original stays exactly as stored (FR-3.2, FR-8.1); this module
reads it and returns short plain strings for a list row. Nothing here is ever rendered as HTML.
"""

import html
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

TITLE_CHARS = 80
PREVIEW_CHARS = 140
# A line is cut to this many characters before any pattern runs: a title or preview never needs
# more, and it keeps the work on a hostile line (one long run of `**a `) bounded (review I3).
LINE_CHARS = 2000

_KIND_WORDS = {"text": "Note", "image": "Photo", "audio": "Voice note"}

# Text an owner writes: formatted as markdown. Anything else held as text (CSV, HTML, a script)
# is external data, named by its file and never formatted.
_NOTE_TYPES = ("text/markdown", "text/x-markdown", "text/plain", "")

_FRONT = re.compile(r"\A﻿?---[ \t]*\r?\n(.*?)\r?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|\Z)", re.S)
_FENCE = re.compile(r"^\s{0,3}(```|~~~)")
_KEY = re.compile(r"(?m)^[^\W\d][\w .-]*?\s*:(?:\s|$)")
_HEADING = re.compile(r"^\s{0,3}(?:>\s*)*#{1,6}(?:\s|$)")

_PREFIX = [
    re.compile(r"^\s*>\s?"),  # quote
    re.compile(r"^\s*#{1,6}(?:\s+|$)"),  # heading
    re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s+"),  # list bullet or number
    re.compile(r"^\s*\[[ xX/\-]\]\s+"),  # checkbox
    re.compile(r"^\s*\[![^\]]*\][+-]?\s*"),  # callout marker
]
_INLINE: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"<(script|style)\b.{0,2000}?</\1\s*>", re.S | re.I), " "),
    (re.compile(r"<!--.{0,2000}?-->", re.S), " "),
    (re.compile(r"<(https?://[^>\s]+)>"), r"\1"),
    (re.compile(r"</?[A-Za-z][^<>]*>"), " "),
    (re.compile(r"!\[\[[^\]]*\]\]"), " "),
    (re.compile(r"!\[[^\]]*\]\([^)]*\)"), " "),
    (re.compile(r"\[\[[^\]|]*\|([^\]]*)\]\]"), r"\1"),
    (re.compile(r"\[\[([^\]#|]*)#([^\]|]*)\]\]"), r"\1 › \2"),
    (re.compile(r"\[\[([^\]]*)\]\]"), r"\1"),
    (re.compile(r"\[([^\]]*)\]\([^)]*\)"), r"\1"),
    (re.compile(r"(\*\*|__)(?=\S)(.{1,500}?)(?<=\S)\1"), r"\2"),
    (re.compile(r"~~(?=\S)(.{1,500}?)(?<=\S)~~"), r"\1"),
    (re.compile(r"==(?=\S)(.{1,500}?)(?<=\S)=="), r"\1"),
    (re.compile(r"(?<![\w*\\])\*(?=\S)([^*]+?)(?<=\S)\*(?![\w*])"), r"\1"),
    (re.compile(r"(?<![\w\\])_(?=\S)([^_]+?)(?<=\S)_(?!\w)"), r"\1"),
    (re.compile(r"(`+)(.{1,500}?)\1"), r"\2"),
    (re.compile(r"\\([\\`*_{}\[\]()#+\-.!|>~=<])"), r"\1"),
]
_SPACE = re.compile(r"\s+")
# Control characters and bidi overrides: garbage or reversed text in a title (review Minor 3).
# Zero-width joiners stay: Urdu and emoji need them.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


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
    s = _CONTROL.sub("", line[:LINE_CHARS].lstrip("﻿"))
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
    # Again after decoding: "&#x202e;" is an override once unescaped (review R2).
    return _SPACE.sub(" ", _CONTROL.sub("", html.unescape(s))).strip()


def _meaningful(s: str) -> bool:
    """A letter, a digit or a symbol such as an emoji (So), so an emoji-only note keeps it."""
    return any(ch.isalnum() or unicodedata.category(ch) == "So" for ch in s)


def _front(text: str) -> tuple[str | None, str]:
    """(front-matter title, body): the front matter skipped, its `title:` if it has one."""
    m = _FRONT.match(text)
    if m is None or not _KEY.search(m.group(1)):
        # No `key:` line: a rule, some words and a rule, which are the note's own text.
        return None, text.lstrip("﻿")
    found = re.search(r"(?m)^title\s*:[ \t]*(.*?)\s*$", m.group(1))
    t = None
    if found:
        v = found.group(1)
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        t = clean_line(v) or None
    return t, text[m.end() :]


_Kind = Literal["heading", "line", "code"]


def _scan(body: str) -> list[tuple[_Kind, str]]:
    """(what it is, the raw line cut to LINE_CHARS) for every line but fence marks. Cheap: no
    line is cleaned here, so a long note costs one pass (review I3)."""
    out: list[tuple[_Kind, str]] = []
    fence: str | None = None
    for raw in body.splitlines():
        line = raw[:LINE_CHARS]
        f = _FENCE.match(line)
        if f:
            fence = None if fence == f.group(1) else (fence or f.group(1))
            continue
        if fence is not None:
            out.append(("code", line))
        else:
            out.append(("heading" if _HEADING.match(line) else "line", line))
    return out


def _clean(kind: _Kind, raw: str) -> str:
    return _SPACE.sub(" ", _CONTROL.sub("", raw)).strip() if kind == "code" else clean_line(raw)


def _meaningful_lines(lines: list[tuple[_Kind, str]], start: int = 0) -> Iterator[tuple[int, str]]:
    for n in range(start, len(lines)):
        clean = _clean(*lines[n])
        if _meaningful(clean):
            yield n, clean


def _preview(parts: Iterator[str] | list[str]) -> str | None:
    """The parts joined and cut, reading only as many as PREVIEW_CHARS needs."""
    taken: list[str] = []
    size = 0
    for part in parts:
        taken.append(part)
        size += len(part) + 1
        if size > PREVIEW_CHARS:
            break
    joined = " ".join(taken).strip()
    return _cut(joined, PREVIEW_CHARS) if joined else None


def _rest(lines: list[tuple[_Kind, str]], start: int) -> str | None:
    return _preview(c for _, c in _meaningful_lines(lines, start))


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
    """A note's (title, preview) from its own words; (None, None) when it has none. Only the
    lines needed are cleaned: the title's, and those after it up to the preview's length."""
    fm_title, body = _front(text)
    lines = _scan(body)
    if fm_title is not None:
        return _cut(fm_title, TITLE_CHARS), _rest(lines, 0)
    # The first heading; else the first line outside a code block; else the first code line.
    for want in ("heading", "line", "code"):
        for n, (kind, raw) in enumerate(lines):
            if kind != want:
                continue
            clean = _clean(kind, raw)
            if _meaningful(clean):
                return _cut(clean, TITLE_CHARS), _rest(lines, n + 1)
    return None, None


def _without(s: str, tag: str) -> str:
    """`s` with every <tag>…</tag> block taken out, in one pass; an unclosed one takes the rest."""
    lower = s.lower()
    out: list[str] = []
    at = 0
    opener = "<" + tag
    while True:
        start = lower.find(opener, at)
        if start == -1:
            out.append(s[at:])
            break
        out.append(s[at:start])
        close = lower.find("</" + tag, start + len(opener))
        if close == -1:
            break
        end = lower.find(">", close)
        at = len(s) if end == -1 else end + 1
    return " ".join(out)


def _comments_out(s: str) -> str:
    out: list[str] = []
    at = 0
    while True:
        start = s.find("<!--", at)
        if start == -1:
            out.append(s[at:])
            break
        out.append(s[at:start])
        end = s.find("-->", start + 4)
        if end == -1:
            break
        at = end + 3
    return " ".join(out)


_TITLE_TAG = re.compile(r"<title[^>]{0,200}>(.{0,500}?)</title", re.S | re.I)


def _html_words(text: str) -> str | None:
    """An HTML page's words for a preview: scripts, styles, its title and comments taken out in
    linear time (review I3), then the tags."""
    s = _comments_out(text)
    for tag in ("script", "style", "title"):
        s = _without(s, tag)
    s = re.sub(r"<[^<>]*>", " ", s)
    return _preview([_SPACE.sub(" ", _CONTROL.sub("", html.unescape(s[: PREVIEW_CHARS * 50])))])


def _html_title(text: str) -> str | None:
    m = _TITLE_TAG.search(text[:100_000])
    if m is None:
        return None
    t = clean_line(m.group(1))
    return _cut(t, TITLE_CHARS) if _meaningful(t) else None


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
            page_title = _html_title(text) if main == "text/html" else None
            if page_title is not None:
                return Display(page_title, preview)
        t, p = _from_text(text)
        if t is not None:
            return Display(t, p)
        return Display(named or kind, None)
    t, p = _from_text(reading) if reading else (None, None)
    if form == "image" and t is not None:
        return Display(t, p)
    if named is not None:
        whole = _rest(_scan(reading), 0) if reading else None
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
