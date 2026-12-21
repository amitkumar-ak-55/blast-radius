"""Bounded property lookup for literal request options and one adapter binding."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from tree_sitter import Node


@dataclass(frozen=True)
class Property:
    state: Literal["known", "absent", "unknown", "invalidated"]
    value: str = ""


def lookup(
    node: Node | None, key: str, objects: dict[str, Property], values: dict[str, str],
) -> Property:
    """Replay object literal overwrites for one property. Unknown keys may overwrite it."""
    result = Property("absent")
    if node is None:
        return result
    if node.type == "identifier":
        return objects.get((node.text or b"").decode(), Property("unknown"))
    if node.type != "object" or node.has_error:
        return Property("invalidated")
    for entry in node.named_children:
        if entry.type == "comment":
            continue
        if entry.type == "spread_element":
            operand = entry.named_children[0] if entry.named_children else None
            # Only parameter spreads are bound. Nested object spreads exceed this model.
            spread = (lookup(operand, key, objects, values)
                      if operand is not None and operand.type == "identifier"
                      else Property("unknown"))
            if spread.state != "absent":
                result = spread
            continue
        if entry.type == "shorthand_property_identifier":
            name = (entry.text or b"").decode()
            if name == key:
                result = Property("known", values[key]) if key in values else Property("unknown")
            continue
        field = entry.child_by_field_name("key")
        if entry.type != "pair" or field is None or field.type == "computed_property_name":
            result = Property("unknown")
            continue
        name = (field.text or b"").decode().strip("\"'")
        if "\\" in name or name == "__proto__":
            result = Property("invalidated")
            continue
        if name != key:
            continue
        value = entry.child_by_field_name("value")
        raw = (value.text or b"").decode() if value else ""
        result = Property("unknown")
        if value and value.type == "string" and "\\" not in raw:
            result = Property("known", raw[1:-1])
        elif value and value.type == "identifier" and raw in values:
            result = Property("known", values[raw])
    return result
