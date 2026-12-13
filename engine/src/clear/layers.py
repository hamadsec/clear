"""Who may see an item: the layer is assigned by code, never by a model (FR-11.1)."""

from dataclasses import dataclass
from typing import Literal

Layer = Literal["locked", "own", "external"]
# "file": kept as given, type not identified (D4)
Form = Literal["text", "image", "audio", "document", "file"]


@dataclass(frozen=True)
class Actor:
    kind: Literal["owner", "client", "service"]
    name: str


def assign_layer(*, locked: bool, actor: Actor) -> tuple[Layer, str]:
    """Return (layer, basis). Anything not provably the owner is external (FR-11.5)."""
    if locked:
        return "locked", "lock toggle"
    if actor.kind == "owner":
        return "own", "captured by the owner"
    return "external", "origin is not the owner"


def layer_for_import(choice: Literal["own", "external"]) -> tuple[Layer, str]:
    """The owner chooses one layer for a whole import batch; code records that as the basis."""
    return choice, f"imported; the owner chose {choice} for the batch"
