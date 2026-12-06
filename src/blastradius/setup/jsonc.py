"""Stdlib JSONC parsing and surgical comment-preserving edits for client configs."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any


class JsoncEditError(ValueError):
    """Raised when a JSONC file cannot be parsed or safely edited surgically."""


@dataclass(frozen=True)
class _PropSpan:
    name: str
    prop_start: int
    val_start: int
    val_end: int


def strip_jsonc(raw: str) -> str:
    """Strip ``//``, ``/* */`` comments and trailing commas outside string literals."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_str = False
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(raw[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] not in ("\r", "\n"):
                i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "*":
            end = raw.find("*/", i + 2)
            if end == -1:
                raise JsoncEditError("unterminated /* block comment")
            i = end + 2
            continue
        out.append(ch)
        i += 1

    stripped = "".join(out)
    # Remove trailing commas before } or ] outside strings.
    final: list[str] = []
    j = 0
    m = len(stripped)
    in_str = False
    while j < m:
        ch = stripped[j]
        if in_str:
            final.append(ch)
            if ch == "\\" and j + 1 < m:
                final.append(stripped[j + 1])
                j += 2
                continue
            if ch == '"':
                in_str = False
            j += 1
            continue
        if ch == '"':
            in_str = True
            final.append(ch)
            j += 1
            continue
        if ch == ",":
            k = j + 1
            while k < m and stripped[k].isspace():
                k += 1
            if k < m and stripped[k] in ("}", "]"):
                j += 1
                continue
        final.append(ch)
        j += 1
    return "".join(final)


def has_jsonc_syntax(raw: str) -> bool:
    """Return True when raw contains JSONC comments or trailing commas."""
    try:
        json.loads(raw)
        return False
    except json.JSONDecodeError:
        return True


def parse_jsonc(raw: str | None, path: str) -> dict[str, Any]:
    """Parse a JSON or JSONC object, rejecting non-object or invalid payloads."""
    if not raw or not raw.strip():
        return {}
    try:
        cleaned = strip_jsonc(raw)
        data = json.loads(cleaned)
    except (JsoncEditError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"expected a JSON object in {path}")
    return data


def _skip_ws_comments(raw: str, idx: int) -> int:
    n = len(raw)
    while idx < n:
        if raw[idx].isspace():
            idx += 1
        elif raw[idx : idx + 2] == "//":
            idx += 2
            while idx < n and raw[idx] not in ("\r", "\n"):
                idx += 1
        elif raw[idx : idx + 2] == "/*":
            end = raw.find("*/", idx + 2)
            if end == -1:
                raise JsoncEditError("unterminated block comment")
            idx = end + 2
        else:
            break
    return idx


def _scan_string_end(raw: str, start: int) -> int:
    i = start + 1
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            return i + 1
        i += 1
    raise JsoncEditError("unterminated string literal")


def _scan_value_end(raw: str, start: int) -> int:
    ch = raw[start]
    if ch == '"':
        return _scan_string_end(raw, start)
    if ch in ("{", "["):
        depth = 0
        i = start
        n = len(raw)
        while i < n:
            i = _skip_ws_comments(raw, i) if raw[i] not in ('"', "{", "}", "[", "]") else i
            c = raw[i]
            if c == '"':
                i = _scan_string_end(raw, i)
                continue
            if c == "/" and raw[i : i + 2] in ("//", "/*"):
                i = _skip_ws_comments(raw, i)
                continue
            if c in ("{", "["):
                depth += 1
            elif c in ("}", "]"):
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        raise JsoncEditError("unterminated composite value")
    i = start
    n = len(raw)
    while (
        i < n
        and raw[i] not in (",", "}", "]", "\r", "\n")
        and raw[i : i + 2] not in ("//", "/*")
    ):
        i += 1
    while i > start and raw[i - 1].isspace():
        i -= 1
    return i


def _scan_object(raw: str, obj_start: int) -> tuple[int, list[_PropSpan]]:
    """Return (closing_brace_index, properties) for an object starting at ``{``."""
    idx = _skip_ws_comments(raw, obj_start + 1)
    props: list[_PropSpan] = []
    n = len(raw)
    while idx < n:
        if raw[idx] == "}":
            return idx, props
        if raw[idx] != '"':
            raise JsoncEditError("unsupported JSONC construct inside object")
        key_start = idx
        key_end = _scan_string_end(raw, key_start)
        key_name = str(json.loads(raw[key_start:key_end]))
        idx = _skip_ws_comments(raw, key_end)
        if idx >= n or raw[idx] != ":":
            raise JsoncEditError("expected ':' after object key")
        idx = _skip_ws_comments(raw, idx + 1)
        val_start = idx
        val_end = _scan_value_end(raw, val_start)
        props.append(
            _PropSpan(
                name=key_name,
                prop_start=key_start,
                val_start=val_start,
                val_end=val_end,
            )
        )
        idx = _skip_ws_comments(raw, val_end)
        if idx < n and raw[idx] == ",":
            idx = _skip_ws_comments(raw, idx + 1)
        elif idx < n and raw[idx] != "}":
            raise JsoncEditError("expected ',' or '}' after object property")
    raise JsoncEditError("unterminated JSONC object")


def _indent_block(serialized: str, indent: str) -> str:
    lines = serialized.splitlines()
    if len(lines) <= 1:
        return serialized
    return "\n".join([lines[0], *(f"{indent}{line}" for line in lines[1:])])


def _line_indent_at(raw: str, pos: int) -> str:
    line_start = raw.rfind("\n", 0, pos) + 1
    match = re.match(r"[ \t]*", raw[line_start:pos])
    return match.group(0) if match else ""


def _insert_into_object(raw: str, obj_start: int, key: str, value: Any) -> str:
    close_idx, props = _scan_object(raw, obj_start)
    existing = next((p for p in props if p.name == key), None)
    parent_indent = _line_indent_at(raw, obj_start)
    child_indent = f"{parent_indent}  " if not props else _line_indent_at(raw, props[0].prop_start)
    rendered_val = _indent_block(json.dumps(value, indent=2, sort_keys=True), child_indent)
    if existing is not None:
        inner = raw[existing.val_start : existing.val_end]
        if "//" in strip_jsonc(inner) or inner != strip_jsonc(inner):
            # Comments inside the replaced value itself cannot be preserved automatically.
            if "//" in inner or "/*" in inner:
                raise JsoncEditError("comments inside target value")
        return raw[: existing.val_start] + rendered_val + raw[existing.val_end :]

    entry_text = f"{child_indent}{json.dumps(key)}: {rendered_val}"
    close_line_start = raw.rfind("\n", 0, close_idx) + 1
    if not props:
        if "\n" in raw[obj_start:close_idx]:
            return raw[:close_line_start] + entry_text + "\n" + raw[close_line_start:]
        return raw[:close_idx] + entry_text.strip() + raw[close_idx:]

    last = props[-1]
    between = raw[last.val_end : close_idx]
    has_comma = "," in strip_jsonc(between)
    prefix = (
        raw[: last.val_end]
        + ("" if has_comma else ",")
        + raw[last.val_end : close_line_start]
    )
    if not prefix.endswith("\n"):
        prefix += "\n"
    return prefix + entry_text + "\n" + raw[close_line_start:]


def surgical_set_jsonc_key(raw: str, path: str, dotted_key: str, value: Any) -> str:
    """Set a 1- or 2-segment dotted key in JSONC while preserving surrounding comments."""
    parse_jsonc(raw, path)
    root_start = _skip_ws_comments(raw, 0)
    if root_start >= len(raw) or raw[root_start] != "{":
        raise JsoncEditError(f"{path}: expected top-level object")
    parts = dotted_key.split(".")
    if len(parts) == 1:
        return _insert_into_object(raw, root_start, parts[0], value)
    if len(parts) == 2:
        parent_key, child_key = parts
        _, top_props = _scan_object(raw, root_start)
        parent = next((p for p in top_props if p.name == parent_key), None)
        if parent is None:
            return _insert_into_object(raw, root_start, parent_key, {child_key: value})
        if raw[parent.val_start] != "{":
            raise ValueError(f"{path}: {parent_key} must be an object")
        return _insert_into_object(raw, parent.val_start, child_key, value)
    raise JsoncEditError("only 1- or 2-level JSONC paths are supported surgically")


def surgical_remove_jsonc_key(raw: str, path: str, dotted_key: str) -> str:
    """Remove a 1- or 2-segment dotted key from JSONC while preserving comments."""
    parse_jsonc(raw, path)
    root_start = _skip_ws_comments(raw, 0)
    if root_start >= len(raw) or raw[root_start] != "{":
        return raw
    parts = dotted_key.split(".")
    obj_start = root_start
    target_key = parts[0]
    if len(parts) == 2:
        _, top_props = _scan_object(raw, root_start)
        parent = next((p for p in top_props if p.name == parts[0]), None)
        if parent is None or raw[parent.val_start] != "{":
            return raw
        obj_start = parent.val_start
        target_key = parts[1]
    elif len(parts) > 2:
        return raw

    close_idx, props = _scan_object(raw, obj_start)
    idx_match = next((i for i, p in enumerate(props) if p.name == target_key), None)
    if idx_match is None:
        return raw
    prop = props[idx_match]
    # Remove from start of this property line through trailing comma (or comma before it if last).
    line_start = raw.rfind("\n", 0, prop.prop_start)
    has_blank_prefix = (
        line_start != -1 and raw[line_start + 1 : prop.prop_start].strip() == ""
    )
    start_cut = line_start + 1 if has_blank_prefix else prop.prop_start
    after = _skip_ws_comments(raw, prop.val_end)
    if after < close_idx and raw[after] == ",":
        end_cut = after + 1
        if end_cut < len(raw) and raw[end_cut : end_cut + 2] == "\r\n":
            end_cut += 2
        elif end_cut < len(raw) and raw[end_cut] == "\n":
            end_cut += 1
        return raw[:start_cut] + raw[end_cut:]

    # Last property in object: also remove preceding comma on the previous property if present.
    if idx_match > 0:
        prev = props[idx_match - 1]
        comma_pos = raw.find(",", prev.val_end, prop.prop_start)
        if comma_pos != -1:
            end_cut = prop.val_end
            if end_cut < len(raw) and raw[end_cut : end_cut + 2] == "\r\n":
                end_cut += 2
            elif end_cut < len(raw) and raw[end_cut] == "\n":
                end_cut += 1
            return raw[:comma_pos] + raw[comma_pos + 1 : start_cut] + raw[end_cut:]
    end_cut = prop.val_end
    if end_cut < len(raw) and raw[end_cut : end_cut + 2] == "\r\n":
        end_cut += 2
    elif end_cut < len(raw) and raw[end_cut] == "\n":
        end_cut += 1
    return raw[:start_cut] + raw[end_cut:]
