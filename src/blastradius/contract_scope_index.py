"""Scope candidate consumer files for dirty contract checks without full-map scans."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def _groups_for_targets(res: Any, target_files: set[str]) -> set[str]:
    groups: set[str] = set()
    for group, targets in getattr(res, "candidate_targets", {}).items():
        if any(file in target_files for _name, file in targets):
            groups.add(group)
    return groups


def _direct_dependents(res: Any, target_files: set[str]) -> set[str]:
    dependents: set[str] = set()
    if res is None or not target_files:
        return dependents
    groups = _groups_for_targets(res, target_files)
    for edge in getattr(res, "edges", ()):
        if edge.target_file in target_files or (
            edge.candidate_group and edge.candidate_group in groups
        ):
            dependents.add(edge.source_file)
    return dependents


def collect_contract_candidate_files(
    targets: Iterable[str],
    base_sources: Mapping[str, str],
    curr_res: Any,
    base_res: Any,
    known_files: set[str],
) -> set[str]:
    """Return repository paths whose FileFacts may reference a changed target."""
    relevant = set(targets) | set(base_sources)
    if not relevant:
        return set()
    candidates: set[str] = set(relevant)
    for res in (curr_res, base_res):
        candidates |= _direct_dependents(res, relevant)
    # TS/d.ts edits can turn direct .tsx/.jsx importers into JSX prop producers,
    # whose downstream .tsx/.jsx consumers are 2 hops away from the edited file.
    if any(f.endswith((".ts", ".tsx", ".d.ts")) for f in relevant):
        jsx_hop1 = {f for f in candidates if f.endswith((".tsx", ".jsx"))}
        if jsx_hop1:
            for res in (curr_res, base_res):
                for dep in _direct_dependents(res, jsx_hop1):
                    if dep.endswith((".tsx", ".jsx")):
                        candidates.add(dep)
    return candidates & (known_files | relevant)
