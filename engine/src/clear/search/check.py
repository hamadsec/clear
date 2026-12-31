"""The summary check (Architecture 6.6, plan addition 6): code, not a model, decides whether a
summary may be shown. It is withheld when it holds a number, a link, an e-mail address or a
quoted phrase that none of the quotes it cites holds, or when it is empty. Whether it cites
only excerpts it was given is checked by the caller, which knows how many there were.

What a summary says in words alone (an opinion, praise) is beyond a check like this; the prompt
forbids it (FR-6.7) and the owner sees it labelled as written by AI, above the quotes.

The reasons are fixed sentences: no summary or quote text ever reaches one.
"""

import re
import unicodedata

EMPTY = "the summary is empty"
NUMBER_NOT_QUOTED = "the summary holds a number that is not in the quotes it cites"
LINK_NOT_QUOTED = "the summary holds a link or an address that is not in the quotes it cites"
PHRASE_NOT_QUOTED = "the summary quotes words that are not in the quotes it cites"

NUMBER = re.compile(r"\d+(?:[.,:/-]\d+)*")
_SPACES = dict.fromkeys(map(ord, "      "), None)
_LINKS = (
    re.compile(r"https?://\S+", re.IGNORECASE),
    re.compile(r"www\.\S+", re.IGNORECASE),
    re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),
    # A bare domain, with or without a path: no scheme, no www, no @ (Phase 4 review M2).
    # The last label is lower-case ASCII letters, so a date or a decimal is never one.
    re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}\b(?:/\S*)?"),
)
_TRAILING = ".,;:!?)]}>'\"»”’"
_PHRASES = re.compile(r'"([^"]{3,})"|“([^”]{3,})”|«([^»]{3,})»|„([^“”]{3,})[“”]')


def _digits(text: str) -> str:
    """Every decimal digit of any script as its ASCII digit (Urdu ۱۵۰۰ is 1500)."""
    return "".join(
        str(unicodedata.digit(ch))
        if ch.isdigit() and unicodedata.digit(ch, None) is not None
        else ch
        for ch in text
    )


def _numbers(text: str) -> set[str]:
    """The number tokens of `text`, with spaces and thin spaces removed first."""
    return set(NUMBER.findall(_digits(text).translate(_SPACES)))


def summary_problem(text: str, cited_excerpts: list[str]) -> str | None:
    """None when the summary may be shown; else a fixed sentence saying why it is withheld."""
    if not text.strip():
        return EMPTY
    quoted_numbers: set[str] = set()
    for excerpt in cited_excerpts:
        quoted_numbers |= _numbers(excerpt)
    if not _numbers(text) <= quoted_numbers:
        return NUMBER_NOT_QUOTED
    for pattern in _LINKS:
        for m in pattern.finditer(text):
            link = m.group().rstrip(_TRAILING)
            if not any(link in excerpt for excerpt in cited_excerpts):
                return LINK_NOT_QUOTED
    for m in _PHRASES.finditer(text):
        phrase = next(g for g in m.groups() if g is not None).strip()
        if not any(phrase in excerpt for excerpt in cited_excerpts):
            return PHRASE_NOT_QUOTED
    return None
