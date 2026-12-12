"""Strict final-response token budgeting with a documented minimum envelope."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from typing import Any

_ENCODER = json.JSONEncoder(sort_keys=True, ensure_ascii=False)
_AFFECTED_KEY_CHARS = len('"affected"') + 2

_NON_SAFETY_OPTIONAL_FIELDS: tuple[str, ...] = (
    "co_change_files",
    "calibrated",
    "risk_factors",
    "contracts",
    "source_definitions",
    "edit_scope",
)
_DEFERRED_OPTIONAL_FIELDS: tuple[str, ...] = (
    "migration_advisory",
    "layer_2_modules",
    "test_files",
)
_SAFETY_OPTIONAL_FIELDS: tuple[str, ...] = (
    "warnings",
    "blind_spots",
    "boundary_violations",
    "stale_files",
)


def estimate_tokens(payload: Any) -> int:
    """Estimate JSON tokens deterministically using ceil(chars / 3.8).

    ``ensure_ascii=False`` keeps non-ASCII text at one character per symbol so the
    estimate matches the UTF-8 JSON that MCP actually sends.
    """
    return math.ceil(len(_ENCODER.encode(payload)) / 3.8)


def _fits(payload: dict[str, Any], max_tokens: int) -> bool:
    return estimate_tokens(payload) <= max_tokens


def _entry_direct_site_count(entry: dict[str, Any]) -> int:
    """Count confirmed sites still attached to one affected entry.

    Sites removed by earlier packing are already folded into
    ``omitted_direct_sites``, so an entry without a ``sites`` list contributes
    nothing here.
    """
    sites = entry.get("sites")
    if not isinstance(sites, list):
        return 0
    return sum(
        1
        for site in sites
        if isinstance(site, dict) and site.get("confidence") != "name-match-only"
    )


_SAFETY_ITEM_CAP = 3


def _minimum_envelope(
    payload: dict[str, Any], max_tokens: int | None = None
) -> dict[str, Any]:
    """Return the smallest useful response: status plus truncation counts.

    Non-empty safety fields (warnings, blind spots, boundary violations, stale
    files) are preserved compactly instead of being silently dropped. When a
    token ceiling is supplied, oversized safety lists are shortened first and
    only removed if the envelope still cannot fit.
    """
    omitted = int(payload.get("omitted_direct_sites", 0))
    affected = payload.get("affected")
    if isinstance(affected, list):
        omitted += sum(
            _entry_direct_site_count(entry)
            for entry in affected
            if isinstance(entry, dict)
        )
    risk_status = payload.get("risk_status")
    if not risk_status:
        risk_status = "available" if payload.get("risk_score") is not None else "unavailable"
    envelope: dict[str, Any] = {
        "affected": [],
        "change_type": payload.get("change_type", ""),
        "layer_2_modules": [],
        "mutation_kind": payload.get("mutation_kind", ""),
        "omitted_direct_sites": omitted,
        "risk_level": payload.get("risk_level"),
        "risk_score": payload.get("risk_score"),
        "risk_status": risk_status,
        "total_affected": int(payload.get("total_affected", 0)),
        "total_contracts": int(payload.get("total_contracts", 0)),
        "truncated": True,
    }
    if "error" in payload:
        envelope["error"] = payload["error"]
    if "recovery_hint" in payload:
        envelope["recovery_hint"] = payload["recovery_hint"]
    for key in _SAFETY_OPTIONAL_FIELDS:
        value = payload.get(key)
        if value:
            envelope[key] = value
    if max_tokens is not None:
        _compact_safety_fields(envelope, max_tokens)
    return envelope


def _compact_safety_fields(envelope: dict[str, Any], max_tokens: int) -> None:
    """Shorten, then drop, safety lists until the minimum envelope fits."""
    present = [key for key in _SAFETY_OPTIONAL_FIELDS if key in envelope]
    for key in present:
        value = envelope[key]
        if isinstance(value, list) and len(value) > _SAFETY_ITEM_CAP:
            envelope[key] = value[:_SAFETY_ITEM_CAP]
    while present and not _fits(envelope, max_tokens):
        key = max(
            present,
            key=lambda k: (
                estimate_tokens(envelope[k]),
                -_SAFETY_OPTIONAL_FIELDS.index(k),
            ),
        )
        value = envelope[key]
        if isinstance(value, list) and len(value) > 1:
            envelope[key] = value[:-1]
            continue
        envelope.pop(key)
        present.remove(key)


def _longest_fitting_prefix(total: int, fits: Callable[[int], bool]) -> int:
    """Return the largest prefix length in ``[0, total]`` that ``fits`` accepts.

    Probes grow geometrically, so a payload whose surviving prefix is far smaller
    than the total never evaluates the dropped tail at all.
    """
    if total == 0 or not fits(1):
        return 0
    good = 1
    probe = 2
    while probe <= total and fits(probe):
        good = probe
        probe *= 2
    if probe > total:
        if fits(total):
            return total
        bad = total
    else:
        bad = probe
    while bad - good > 1:
        mid = (good + bad) // 2
        if fits(mid):
            good = mid
        else:
            bad = mid
    return good


def _copy_entries(affected: list[Any]) -> list[Any]:
    """Copy entry dicts so trimming never mutates the caller's payload."""
    return [dict(entry) if isinstance(entry, dict) else entry for entry in affected]


def enforce_response_budget(
    payload: dict[str, Any],
    max_tokens: int,
) -> dict[str, Any]:
    """Trim a response until the final serialized JSON fits ``max_tokens``.

    The minimum envelope is always returned when even the mandatory fields cannot
    fit. It preserves status and truncation counts, including
    ``omitted_direct_sites`` and ``total_affected``.
    """
    if max_tokens < 1:
        raise ValueError(f"max_tokens must be >= 1, got {max_tokens}")

    result = dict(payload)
    affected = result.get("affected")
    if isinstance(affected, list):
        affected = _copy_entries(affected)
        result["affected"] = affected
    result.setdefault("omitted_direct_sites", 0)
    if _fits(result, max_tokens):
        return result

    result["truncated"] = True
    affected = result.get("affected")
    if isinstance(affected, list):
        for entry in affected:
            if isinstance(entry, dict):
                entry.pop("snippet", None)
        if _fits(result, max_tokens):
            return result

    for key in _NON_SAFETY_OPTIONAL_FIELDS:
        if key in result:
            result.pop(key)
            if _fits(result, max_tokens):
                return result

    if isinstance(affected, list):
        omitted = int(result.get("omitted_direct_sites", 0))
        for entry in affected:
            if not isinstance(entry, dict):
                continue
            sites = entry.pop("sites", None)
            if isinstance(sites, list):
                omitted += sum(
                    1
                    for site in sites
                    if isinstance(site, dict)
                    and site.get("confidence") != "name-match-only"
                )
        result["omitted_direct_sites"] = omitted
        if _fits(result, max_tokens):
            return result

        # Keep the longest prefix that fits. Entry sizes are measured lazily, so a
        # payload whose surviving prefix is small never serializes every dropped
        # entry; probes grow geometrically and each candidate check is O(1) after
        # the entry has been measured once.
        counts = [_entry_direct_site_count(entry) for entry in affected]
        total_counts = sum(counts)
        prefix_counts = [0] * (len(counts) + 1)
        for index, count in enumerate(counts):
            prefix_counts[index + 1] = prefix_counts[index] + count
        head_keys = [key for key in result if key != "affected"]
        entry_chars: list[int] = []
        char_prefix = [0]

        def _fits_prefix(kept: int) -> bool:
            while len(entry_chars) < kept:
                entry = affected[len(entry_chars)]
                entry_chars.append(len(_ENCODER.encode(entry)))
                char_prefix.append(char_prefix[-1] + entry_chars[-1])
            head = {key: result[key] for key in head_keys}
            head["omitted_direct_sites"] = omitted + total_counts - prefix_counts[kept]
            head_chars = len(_ENCODER.encode(head))
            sep_chars = 2 if head_chars > 2 else 0
            list_chars = 2 if kept == 0 else 2 * kept + char_prefix[kept]
            chars = head_chars + sep_chars + _AFFECTED_KEY_CHARS + list_chars
            return math.ceil(chars / 3.8) <= max_tokens

        best = _longest_fitting_prefix(len(affected), _fits_prefix)
        result["affected"] = affected[:best]
        result["omitted_direct_sites"] = omitted + total_counts - prefix_counts[best]
        if _fits(result, max_tokens):
            return result

    for key in _DEFERRED_OPTIONAL_FIELDS:
        if key in result:
            result.pop(key)
            if _fits(result, max_tokens):
                return result

    for key in _SAFETY_OPTIONAL_FIELDS:
        if key in result:
            result.pop(key)
            if _fits(result, max_tokens):
                return result

    return _minimum_envelope(payload, max_tokens)
