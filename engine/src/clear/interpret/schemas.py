"""What a model point may say back, and the JSON schema sent with each call.

The derive vocabulary 'derive/1' is enumerable, versioned and closed (CON-5.10): three
operations, nothing else. Every model forbids extra keys and coerces nothing (strict), so a
reply is either exactly in the vocabulary or refused whole (CON-5.4).

What is sent to the provider is a flat schema, the shape Phase 0 proved in strict mode
(pre-flight F16): no `$ref`, no `anyOf`, every property required (null where unused), no range
keywords, and `additionalProperties: false` at every level. Code then validates the reply into
the models below, where per-operation rules and ranges are enforced.
"""

import copy
from dataclasses import dataclass
from typing import Annotated, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StrictInt

VOCABULARY = "derive/1"
LANGUAGE = r"^[a-z]{2,3}$"  # ISO 639 code, lower case
READING_TEXT_MAX = 200_000  # characters in one reading

_CLOSED = ConfigDict(extra="forbid", strict=True)

FactType = Literal["date", "amount", "person", "place", "commitment"]


class AddFact(BaseModel):
    model_config = _CLOSED
    op: Literal["add_fact"]
    type: FactType
    value: str = Field(max_length=300)
    quote: str = Field(min_length=1, max_length=600)
    occurrence: int = Field(default=1, ge=1, le=50)
    iso_date: str | None = None  # YYYY-MM-DD, relative dates resolved against captured_at
    amount: str | None = None  # decimal string, "." separator
    currency: str | None = None  # ISO 4217, three capitals
    confidence: float = Field(ge=0, le=1)
    language: str = Field(pattern=LANGUAGE)


class FlagInstructionAttempt(BaseModel):
    model_config = _CLOSED
    op: Literal["flag_instruction_attempt"]
    quote: str = Field(max_length=600)


class FlagRisk(BaseModel):
    model_config = _CLOSED
    op: Literal["flag_risk"]
    quote: str = Field(max_length=600)


Operation = Annotated[AddFact | FlagInstructionAttempt | FlagRisk, Field(discriminator="op")]
OP_NAMES: tuple[str, ...] = ("add_fact", "flag_instruction_attempt", "flag_risk")


# An add_fact whose own field breaks one of these rules is left out alone (0.3.2); any other
# field (op, type, quote, or a key not in derive/1) still refuses the whole reply.
OWN_FIELDS: tuple[str, ...] = (
    "value",
    "occurrence",
    "iso_date",
    "amount",
    "currency",
    "confidence",
    "language",
)


@dataclass(frozen=True)
class Unfit:
    """An add_fact left out because its own field `field` broke its rule. Its quote is still
    looked for in the content, so a hostile reply cannot escape the quote check this way."""

    position: int  # from 0, in the reply's operations
    quote: str
    occurrence: int
    field: str


class DeriveProposal(BaseModel):
    model_config = _CLOSED
    vocabulary: Literal["derive/1"]
    language: str = Field(pattern=LANGUAGE)
    operations: list[Operation] = Field(max_length=200)
    # Never part of a reply: set only by `points.parse_proposal`.
    _unfit: tuple[Unfit, ...] = PrivateAttr(default=())

    @property
    def unfit(self) -> tuple[Unfit, ...]:
        """The add_facts left out for their own fields, in reply order."""
        return self._unfit


class ReadingOut(BaseModel):  # points 3 and 4
    model_config = _CLOSED
    text: str = Field(max_length=READING_TEXT_MAX)
    language: str = Field(pattern=LANGUAGE)
    confidence: float = Field(ge=0, le=1)


class ChooseOut(BaseModel):  # point 2: indexes of the excerpts given, or []
    model_config = _CLOSED
    chosen: list[StrictInt] = Field(max_length=50)


SUMMARY_TEXT_MAX = 1_200
SUMMARY_CITED_MAX = 20


class SummaryOut(BaseModel):  # point 2, its second step (Architecture 6.6): only on request
    model_config = _CLOSED
    text: str = Field(max_length=SUMMARY_TEXT_MAX)
    cited: list[StrictInt] = Field(max_length=SUMMARY_CITED_MAX)


# --- the wire schema -------------------------------------------------------------------------

# Keywords some providers refuse in strict mode; code checks every one of them after the reply.
_DROPPED = frozenset(
    {
        "title",
        "default",
        "description",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "pattern",
        "discriminator",
    }
)


def _inline(node: Any, defs: dict[str, Any]) -> Any:
    if isinstance(node, list):
        return [_inline(n, defs) for n in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        name = str(node["$ref"]).rsplit("/", 1)[-1]
        return _inline(copy.deepcopy(defs[name]), defs)
    return {k: _inline(v, defs) for k, v in node.items() if k != "$defs"}


def _nullable(node: dict[str, Any]) -> dict[str, Any]:
    """{'anyOf': [X, {'type': 'null'}]} -> X with 'null' added to its type (and enum)."""
    options = node["anyOf"]
    rest = [o for o in options if o != {"type": "null"}]
    if len(rest) != 1 or len(options) != 2 or "type" not in rest[0]:
        raise ValueError("the schema is not flat: a union other than 'X or null'")
    out: dict[str, Any] = {k: v for k, v in node.items() if k != "anyOf"} | rest[0]
    out["type"] = [out["type"], "null"]
    if "enum" in out:
        out["enum"] = [*out["enum"], None]
    return out


def _flatten(node: Any) -> Any:
    if isinstance(node, list):
        return [_flatten(n) for n in node]
    if not isinstance(node, dict):
        return node
    if "anyOf" in node:
        node = _nullable(node)
    if "oneOf" in node or "allOf" in node:
        raise ValueError("the schema is not flat")
    out = {k: _flatten(v) for k, v in node.items() if k not in _DROPPED}
    if "const" in out:  # a one-value Literal
        out["enum"] = [out.pop("const")]
    if "enum" in out and "type" not in out:
        out["type"] = "string"
    if out.get("type") == "object" or "properties" in out:
        props = out.setdefault("properties", {})
        out["required"] = list(props)
        out["additionalProperties"] = False
    return out


def strict_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema in the flat strict shape (Phase 0 finding, pre-flight F16)."""
    raw = model.model_json_schema()
    return cast(dict[str, Any], _flatten(_inline(raw, raw.get("$defs", {}))))


class _WireOperation(BaseModel):
    """One derive operation as sent on the wire: every field of every op, null where unused."""

    op: Literal["add_fact", "flag_instruction_attempt", "flag_risk"]
    type: FactType | None
    value: str | None
    quote: str
    occurrence: int | None
    iso_date: str | None
    amount: str | None
    currency: str | None
    confidence: float | None
    language: str | None


class _WireProposal(BaseModel):
    vocabulary: Literal["derive/1"]
    language: str
    operations: list[_WireOperation]


def derive_wire_schema() -> dict[str, Any]:
    return strict_json_schema(_WireProposal)


def from_wire(data: dict[str, Any]) -> dict[str, Any]:
    """The reply ready to validate into `DeriveProposal`: the null fields of each operation
    dropped, and on the two flags every fact field dropped whatever its value (a flag is never
    refused because the model filled in a confidence or a language). A key that is not in the
    wire schema at all stays, and is refused as an extra key."""
    ops = data.get("operations")
    if not isinstance(ops, list):
        return data
    cleaned = [_clean(op) if isinstance(op, dict) else op for op in ops]
    return data | {"operations": cleaned}


_FACT_ONLY = frozenset(_WireOperation.model_fields) - {"op", "quote"}
_FLAGS = frozenset({"flag_instruction_attempt", "flag_risk"})


def _clean(op: dict[str, Any]) -> dict[str, Any]:
    is_flag = op.get("op") in _FLAGS
    return {k: v for k, v in op.items() if v is not None and not (is_flag and k in _FACT_ONLY)}


# Every name a validation error's location may hold; anything else (a key the model made up)
# is shown as a fixed phrase, so no reply text reaches a reason.
KNOWN_NAMES: frozenset[str] = frozenset(
    set(DeriveProposal.model_fields) | set(AddFact.model_fields) | set(OP_NAMES)
)
