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
    windows = out.pop("windows_by_file", None)
    if windows:
        out["windows_omitted"] = sum(map(len, windows.values())) + out.get(
            "windows_omitted", 0
        )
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
    if estimate_tokens(out) <= limit:
        return out
    removed_counts = {
        key: sum(s["conf"] != "name-match-only" for s in rows)
        for key, rows in sites.items()
    }
    ordered = sorted(sites, reverse=True)
    suffix = [0] * (len(ordered) + 1)
    for index in range(len(ordered) - 1, -1, -1):
        suffix[index] = suffix[index + 1] + removed_counts[ordered[index]]
    base_omitted = out.get("omitted_direct_sites", 0)

    def _candidate(kept: int) -> dict[str, Any]:
        probe = dict(out)
        probe["sites_by_file"] = {key: sites[key] for key in ordered[:kept]}
        probe["omitted_direct_sites"] = base_omitted + suffix[kept]
        return probe

    # A monotonic prefix of the sorted site rows fits: binary search the cut
    # instead of re-serializing the whole payload once per removed file.
    low, high = 0, len(ordered)
    best = -1
    while low <= high:
        mid = (low + high) // 2
        if estimate_tokens(_candidate(mid)) <= limit:
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    if best >= 0:
        for key in ordered[best:]:
            sites.pop(key)
        out["omitted_direct_sites"] = base_omitted + suffix[best]
    if not sites:
        out.pop("col_encoding", None)
    if estimate_tokens(out) > limit:
        out.pop("migration_advisory", None)
    return out
