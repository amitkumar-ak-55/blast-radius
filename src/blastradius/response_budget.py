"""Strict final-response token budgeting with a documented minimum envelope."""

from __future__ import annotations

import copy
import json
import math
from typing import Any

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
    """Estimate JSON tokens deterministically using ceil(chars / 3.8)."""
    raw = json.dumps(payload, sort_keys=True)
    return math.ceil(len(raw) / 3.8)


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


def _minimum_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the smallest useful response: status plus truncation counts."""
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
    return envelope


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

    result = copy.deepcopy(payload)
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
        had_sites: set[int] = set()
        for entry in affected:
            if not isinstance(entry, dict):
                continue
            sites = entry.pop("sites", None)
            if isinstance(sites, list):
                had_sites.add(id(entry))
                omitted += sum(
                    1
                    for site in sites
                    if isinstance(site, dict)
                    and site.get("confidence") != "name-match-only"
                )
        result["omitted_direct_sites"] = omitted
        if _fits(result, max_tokens):
            return result

        while affected and not _fits(result, max_tokens):
            entry = affected.pop()
            if isinstance(entry, dict) and id(entry) not in had_sites:
                omitted += _entry_direct_site_count(entry)
            result["omitted_direct_sites"] = omitted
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

    return _minimum_envelope(payload)
