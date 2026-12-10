"""Budget the final compact blast result, including diagnostic and recovery metadata."""

from typing import Any

from blastradius.response_budget import estimate_tokens

_CORE_RECOVERY_HINT = (
    "Truncated in core profile; inspect layer_2_modules and re-query get_blast_radius "
    "per target file, narrower modified_lines, or higher max_tokens."
)


def fit_compact_budget(
    out: dict[str, Any], limit: int, profile: str, safety_keys: tuple[str, ...]
) -> dict[str, Any]:
    """Retain bounded details or the smallest truthful summary when the limit is too small."""
    sites = out["sites_by_file"]
    if out.get("truncated") and profile == "core":
        out["recovery_hint"] = _CORE_RECOVERY_HINT
    if estimate_tokens(out) <= limit:
        return out

    out.pop("next_action", None)
    if out.pop("windows_by_file", None):
        out["windows_omitted"] = sum(map(len, sites.values())) + out.get("windows_omitted", 0)
    for key in ("groups", "exceptions", "contracts", "risk", "source"):
        if estimate_tokens(out) <= limit:
            return out
        out.pop(key, None)
    if estimate_tokens(out) <= limit:
        return out
    out["truncated"] = True
    if profile == "core":
        out["recovery_hint"] = _CORE_RECOVERY_HINT
    # Reserve room for diagnostics and recovery before packing the remaining edit sites.
    summary = {**out, "sites_by_file": {}}
    if sites:
        summary["omitted_direct_sites"] = out.get("omitted_direct_sites", 0) + sum(
            s["conf"] != "name-match-only" for rows in sites.values() for s in rows
        )
    summary.pop("col_encoding", None)
    for key in sorted((k for k in safety_keys if out.get(k)),
                      key=lambda k: estimate_tokens(out[k]), reverse=True):
        if estimate_tokens(summary) <= limit:
            break
        counts = out.setdefault("omitted_by_category", {})
        counts[key] = len(out.pop(key))
        summary["omitted_by_category"] = counts
        summary.pop(key)
    for key in sorted(sites, reverse=True):
        if estimate_tokens(out) <= limit:
            return out
        removed = sites.pop(key)
        out["omitted_direct_sites"] = out.get("omitted_direct_sites", 0) + sum(
            s["conf"] != "name-match-only" for s in removed
        )
    if not sites:
        out.pop("col_encoding", None)
    if estimate_tokens(out) > limit:
        out.pop("migration_advisory", None)
    return out
