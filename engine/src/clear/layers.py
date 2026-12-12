"""Who may see an item: the layer is assigned by code, never by a model (FR-11.1)."""

from dataclasses import dataclass
from typing import Literal

Layer = Literal["locked", "own", "external"]
Form = Literal["text", "image", "audio"]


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
