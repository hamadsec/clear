"""What meaning entries and questions cost, priced from the account's model list. Sends nothing.

Characters are turned into tokens at three to a token (Phase 3's deliberately high rule) and
priced at the model's listed prompt price: the top of the range; the low end is a third of it.
"""

import math
import sqlite3
from dataclasses import dataclass

from clear.interpret import prompts
from clear.interpret.catalog import allowed
from clear.interpret.points import CHOOSE_MAX_TOKENS
from clear.interpret.settings import load_settings
from clear.interpret.spend import CHARS_PER_TOKEN
from clear.items import _VISIBLE
from clear.search.passages import ASK_EXCERPTS, PASSAGE_MAX
from clear.search.words import QUERY_MAX_CHARS

# The framing around each excerpt and the question in a choose prompt, generously.
_CHOOSE_FRAME_CHARS = 2_000


@dataclass(frozen=True)
class VectorEstimate:
    passages: int
    chars: int
    usd_low: float
    usd_high: float
    unpriced: bool  # the embed model has no listed price in the catalog: the dollars are 0


def _price(ops: sqlite3.Connection, point: str) -> tuple[float, float] | None:
    s = load_settings(ops)
    ps = s.points[point]  # type: ignore[index]
    row = allowed(ops, ps.key_slot, ps.model)
    if row is None or row["prompt_usd"] is None:
        return None
    prompt = float(row["prompt_usd"])
    completion = float(row["completion_usd"] or 0.0)
    if not (math.isfinite(prompt) and math.isfinite(completion)):
        return None
    return prompt, completion


def estimate_vectors(
    index: sqlite3.Connection, holdings: sqlite3.Connection, ops: sqlite3.Connection, *, held: bool
) -> VectorEstimate:
    """held: the passages waiting for the owner (D3). Otherwise every passage that is or will be
    embedded (done and wanted): what a rebuild of the meaning entries would spend."""
    visible = {
        r[0]
        for r in holdings.execute(
            f"SELECT i.id FROM item i WHERE i.layer != 'locked' AND {_VISIBLE}"  # noqa: S608
        )
    }
    states = ("held",) if held else ("done", "wanted")
    marks = ",".join("?" for _ in states)
    rows = index.execute(
        f"SELECT item_id, end - start FROM passage WHERE vector IN ({marks})",  # noqa: S608
        states,
    ).fetchall()
    counted = [n for item_id, n in rows if item_id in visible]
    chars = sum(counted)
    price = _price(ops, "embed")
    if price is None:
        return VectorEstimate(len(counted), chars, 0.0, 0.0, unpriced=True)
    high = math.ceil(chars / CHARS_PER_TOKEN) * price[0]
    return VectorEstimate(len(counted), chars, high / 3, high, unpriced=False)


def estimate_question(ops: sqlite3.Connection) -> tuple[float, float]:
    """US dollars for one question, low and high: the question's embedding plus one choose call
    over ASK_EXCERPTS passages of PASSAGE_MAX characters. (0, 0) when a model is unpriced."""
    embed, choose = _price(ops, "embed"), _price(ops, "choose")
    if embed is None or choose is None:
        return 0.0, 0.0
    question = math.ceil(QUERY_MAX_CHARS / CHARS_PER_TOKEN) * embed[0]
    chars = ASK_EXCERPTS * PASSAGE_MAX + len(prompts.CHOOSE_PROMPT) + _CHOOSE_FRAME_CHARS
    high = question + chars / CHARS_PER_TOKEN * choose[0] + CHOOSE_MAX_TOKENS * choose[1]
    return high / 3, high
