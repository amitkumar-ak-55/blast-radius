"""Exact call-site records and deterministic ordering helpers."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

_CONFIDENCE_ORDER: dict[str, int] = {
    "direct": 0,
    "via-import": 1,
    "name-match-only": 2,
}


@dataclass(frozen=True, order=True)
class CallSiteRecord:
    """One confirmed or candidate reference site for a caller."""

    confidence: str
    depth: int
    edge_type: str
    file: str
    line: int
    start_col: int | None = None
    end_col: int | None = None


def site_sort_key(
    site: CallSiteRecord,
) -> tuple[int, str, int, int, int, str, int]:
    """Sort sites by confidence, file, line, start_col, end_col, edge type, then depth."""
    return (
        _CONFIDENCE_ORDER.get(site.confidence, 99),
        site.file,
        site.line,
        site.start_col if site.start_col is not None else -1,
        site.end_col if site.end_col is not None else -1,
        site.edge_type,
        site.depth,
    )


def site_to_dict(
    site: CallSiteRecord, entry_file: str, *, include_cols: bool = False
) -> dict[str, Any]:
    """Serialize a site compactly, omitting the file when it matches the entry."""
    item: dict[str, Any] = {
        "confidence": site.confidence,
        "depth": site.depth,
        "edge_type": site.edge_type,
        "line": site.line,
    }
    if include_cols and site.start_col is not None:
        item["start_col"] = site.start_col
    if include_cols and site.end_col is not None:
        item["end_col"] = site.end_col
    if site.file != entry_file:
        item["file"] = site.file
    return item


def merge_call_sites(*groups: Iterable[CallSiteRecord]) -> list[CallSiteRecord]:
    """Merge site groups, keeping the best record per occurrence."""
    best: dict[tuple[str, int, int | None, int | None, str], CallSiteRecord] = {}
    for group in groups:
        for site in group:
            key = (site.file, site.line, site.start_col, site.end_col, site.edge_type)
            previous = best.get(key)
            if previous is None or site_sort_key(site) < site_sort_key(previous):
                best[key] = site
    return sorted(best.values(), key=site_sort_key)


def confirmed_site_count(sites: Iterable[CallSiteRecord]) -> int:
    """Count sites that are statically confirmed (direct or via-import)."""
    return sum(1 for site in sites if site.confidence != "name-match-only")
