"""The fixed word lists the kind rules look for, in English, Finnish and Urdu (FR-18.16).

Fixed in code, not settings (SRS section 14: no configurable kinds). A word matches at the start
of a word in the quote, the action or the trigger, after NFKC, case folding and collapsing
spaces; so a Finnish stem ("soita") also finds its inflections ("soitan"). A trailing space is
part of the word: "kun " is the word "kun", not the start of "kunta".
"""

import re
import unicodedata

# Rule 1: the next step is not available until something happens (FR-18.5).
GATED = ("if and when", "once ", "when I am", "kun ", "sitten kun", "جب ")
# Rule 4: a choice to make (FR-18.12).
DECIDE = ("decide", "choose", "whether", "päätä", "valitse", "فیصلہ")
# Rule 6: a short errand.
ERRAND = (
    "call",
    "email",
    "buy",
    "pick up",
    "return",
    "book",
    "soita",
    "osta",
    "hae",
    "palauta",
    "varaa",
    "فون",
)


def fold(text: str) -> str:
    """NFKC, case folded, every run of white space one space."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _pattern(word: str) -> re.Pattern[str]:
    return re.compile(r"(?<!\w)" + re.escape(fold(word) + (" " if word.endswith(" ") else "")))


_COMPILED: dict[str, re.Pattern[str]] = {w: _pattern(w) for w in (*GATED, *DECIDE, *ERRAND)}


def found(words: tuple[str, ...], *texts: str | None) -> tuple[str, ...]:
    """The words of `words` found in `texts`, in list order, each once, as shown to the owner
    (folded, no trailing space)."""
    hay = " " + " | ".join(fold(t) for t in texts if t) + " "
    return tuple(fold(w) for w in words if _COMPILED[w].search(hay))
