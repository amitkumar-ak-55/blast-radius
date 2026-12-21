"""Size-bounded session snapshot helpers preserving full file-level prediction sets."""

from __future__ import annotations

import json
from typing import Any


def compress_line_numbers(lines: list[int]) -> tuple[list[int], list[list[int]]]:
    """Return ``(lines, [])`` if small, else ``([], [[start, end], ...])`` ranges."""
    uniq = sorted({int(ln) for ln in lines if int(ln) > 0})
    if len(uniq) <= 256:
        return uniq, []
    ranges: list[list[int]] = []
    start = prev = uniq[0]
    for ln in uniq[1:]:
        if ln == prev + 1:
            prev = ln
        else:
            ranges.append([start, prev])
            start = prev = ln
    ranges.append([start, prev])
    return [], ranges


def expanded_or_interval_match(snap: dict[str, Any], query_lines: list[int]) -> bool:
    """Return True if any line in ``query_lines`` overlaps snapshot lines/ranges."""
    qset = set(query_lines)
    if not qset.isdisjoint(snap.get("modified_lines", ())):
        return True
    for r in snap.get("modified_line_ranges", ()):
        if isinstance(r, (list, tuple)) and len(r) >= 2:
            lo, hi = int(r[0]), int(r[1])
            if any(lo <= q <= hi for q in qset):
                return True
    return False


def snapshot_line_intervals(snap: dict[str, Any]) -> list[tuple[int, int]]:
    """Extract ``(start, end)`` intervals from both expanded and range-encoded lines."""
    intervals = [(int(n), int(n)) for n in snap.get("modified_lines", ())]
    for r in snap.get("modified_line_ranges", ()):
        if isinstance(r, (list, tuple)) and len(r) >= 2:
            intervals.append((int(r[0]), int(r[1])))
    return intervals


def shrink_session_facts(
    facts_dict: dict[str, Any],
    target_symbols: list[str],
    *,
    minimal: bool = False,
) -> dict[str, Any]:
    """Trim bulky per-file AST fields while preserving symbol definition spans."""
    trimmed = dict(facts_dict)
    for drop_key in (
        "calls", "attr_accesses", "type_refs", "string_refs", "blind_spots",
        "env_refs", "state_accesses", "warnings",
    ):
        trimmed.pop(drop_key, None)
    if not minimal and len(json.dumps(trimmed, separators=(",", ":"))) <= 24_000:
        return trimmed
    for drop_key in (
        "jsx_props", "structured_usages", "db_table_refs", "mock_refs",
        "server_action_defs", "server_action_refs", "pydantic_models",
        "structured_types", "route_declarations", "depends_refs",
        "contract_endpoints", "http_client_defs", "http_client_calls",
        "component_props", "next_rewrites", "assignments", "reexports",
    ):
        trimmed.pop(drop_key, None)
    tset = set(target_symbols)
    defs = []
    for d in trimmed.get("definitions", ()):
        if not isinstance(d, dict):
            continue
        if minimal and tset and d.get("qualified_name") not in tset and d.get("kind") != "module":
            continue
        defs.append({
            k: d[k]
            for k in ("name", "qualified_name", "kind", "line_start", "line_end")
            if k in d
        })
    trimmed["definitions"] = defs
    if minimal:
        trimmed.pop("imports", None)
    return trimmed


def _encode_len(data: dict[str, Any]) -> tuple[str, int]:
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n"
    return encoded, len(encoded.encode("utf-8"))


def fit_session_budget(
    data: dict[str, Any],
    record: dict[str, Any],
    *,
    hard_limit: int = 180_000,
) -> str:
    """Enforce ``len(encoded_utf8) <= hard_limit`` while preserving full prediction file sets."""
    snaps: dict[str, Any] = data["snapshots"]
    encoded, size = _encode_len(data)
    while size > hard_limit and len(snaps) > 1:
        snaps.pop(next(iter(snaps)))
        encoded, size = _encode_len(data)
    if size <= hard_limit:
        return encoded

    record["source"] = None
    record["predicted_tests"] = [
        {
            "file": t["file"],
            "references": [],
            "confidence": t.get("confidence", ""),
        }
        if isinstance(t, dict) and "file" in t
        else t
        for t in record.get("predicted_tests", ())
    ]
    if isinstance(record.get("facts"), dict):
        record["facts"] = shrink_session_facts(
            record["facts"], list(record.get("target_symbols", ())), minimal=True
        )
    if len(record.get("modified_lines", ())) > 64:
        lines, ranges = compress_line_numbers(record["modified_lines"])
        if ranges:
            record["modified_lines"] = lines
            record["modified_line_ranges"] = ranges
    encoded, size = _encode_len(data)
    if size <= hard_limit:
        return encoded

    data["high_fan_in_files"] = list(data.get("high_fan_in_files", ()))[:50]
    data["queried_files"] = list(data.get("queried_files", ()))[-50:]
    for site_cap in (50, 10, 0):
        record["predicted_sites"] = list(record.get("predicted_sites", ()))[:site_cap]
        encoded, size = _encode_len(data)
        if size <= hard_limit:
            return encoded

    record["predicted_tests"] = []
    data["high_fan_in_files"] = []
    if isinstance(record.get("facts"), dict):
        record["facts"] = {
            "file": record["facts"].get("file", record.get("target_file", "")),
            "language": record["facts"].get("language", ""),
            "parse_status": record["facts"].get("parse_status", "ok"),
            "definitions": list(record["facts"].get("definitions", ()))[:16],
        }
    encoded, size = _encode_len(data)
    if size <= hard_limit:
        return encoded

    # Last-resort guard if thousands of unique file names exceed hard_limit by themselves.
    record["predictions_truncated"] = True
    for key in ("predicted_files", "predicted_test_files", "breaking_files"):
        items = list(record.get(key, ()))
        if len(items) > 250:
            record[key] = items[:250]
    encoded, size = _encode_len(data)
    while size > hard_limit:
        shrunk = False
        for key in ("predicted_files", "predicted_test_files", "breaking_files"):
            items = list(record.get(key, ()))
            if items:
                record[key] = items[: len(items) // 2]
                shrunk = True
        if not shrunk:
            record["risk_factors"] = []
            encoded, size = _encode_len(data)
            break
        encoded, size = _encode_len(data)
    return encoded
