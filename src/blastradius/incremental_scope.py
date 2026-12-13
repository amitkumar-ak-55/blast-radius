"""Scope expansion, candidate target delta, and ownership helpers for incremental resolve."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from blastradius.extractors.nextjs_proxy import parse_app_router_catchall
from blastradius.indexer import FileFacts
from blastradius.lazy_facts import (
    FLAG_CONTRACTS,
    FLAG_DB,
    FLAG_FASTAPI,
    FLAG_REEXPORT,
    FLAG_STRUCTURED,
    FLAG_SYS_PATH,
    compute_facts_flags,
)
from blastradius.resolver import (
    TS_EXTENSIONS,
    ResolutionResult,
    _language_family,
    _resolve_relative_import,
)
from blastradius.service_ownership import OwnershipIndex, build_ownership_index

DISQUALIFYING_FLAGS = FLAG_SYS_PATH | FLAG_REEXPORT | FLAG_STRUCTURED


def is_special_file(posix_path: str) -> bool:
    """Return True if a file requires full-repo resolution rather than scoped incremental."""
    name = posix_path.rsplit("/", 1)[-1]
    if posix_path.endswith("__init__.py") or parse_app_router_catchall(posix_path) is not None:
        return True
    return name.startswith(("next.config.", "vite.config.", "middleware."))


def expand_import_targets(
    seeds: set[str],
    file_facts: Mapping[str, FileFacts],
    current_hashes: dict[str, str],
    all_mod_index: dict[str, str],
) -> set[str]:
    """Collect 2-hop imported files (plus package __init__.py) from ``seeds``."""
    needed = set(seeds)
    frontier = sorted(seeds)
    for _ in range(2):
        nxt: list[str] = []
        for src in frontier:
            if src not in current_hashes:
                continue
            facts = file_facts[src]
            src_dir = src.rsplit("/", 1)[0] if "/" in src else ""
            for imp in [*facts.imports, *facts.reexports]:
                mod = imp.module
                if facts.language == "python":
                    cand_mod = _resolve_relative_import(src, mod) if mod.startswith(".") else mod
                    for m in filter(None, (cand_mod, f"src.{cand_mod}" if cand_mod else None)):
                        if (tgt := all_mod_index.get(m)) and tgt not in needed:
                            needed.add(tgt)
                            nxt.append(tgt)
                    parts = (cand_mod or "").split(".")
                    for i in range(1, len(parts) + 1):
                        pkg_init = "/".join(parts[:i]) + "/__init__.py"
                        for p_cand in (pkg_init, f"src/{pkg_init}"):
                            if p_cand in current_hashes and p_cand not in needed:
                                needed.add(p_cand)
                                nxt.append(p_cand)
                elif mod.startswith("."):
                    base = Path(src_dir, mod).as_posix() if src_dir else mod
                    norm_base = Path(base).as_posix()
                    for ext in ("", *TS_EXTENSIONS, *(f"/index{e}" for e in TS_EXTENSIONS)):
                        cand = f"{norm_base}{ext}"
                        if cand in current_hashes and cand not in needed:
                            needed.add(cand)
                            nxt.append(cand)
        frontier = nxt
    return needed


def updated_candidate_targets(
    prior: dict[str, list[tuple[str, str]]],
    changed_set: set[str],
    deleted: set[str],
    file_facts: Mapping[str, FileFacts],
) -> dict[str, list[tuple[str, str]]]:
    """Update ``candidate_targets`` only for files in ``changed_set``."""
    out: dict[str, list[tuple[str, str]]] = {}
    for group, targets in prior.items():
        if kept := [(qn, f) for qn, f in targets if f not in changed_set]:
            out[group] = kept
    for f in sorted(changed_set - deleted):
        facts = file_facts[f]
        fam = _language_family(f, {f: facts})
        for defn in facts.definitions:
            if defn.kind == "module":
                continue
            out.setdefault(f"{fam}:{defn.name}", []).append((defn.qualified_name, f))
    return out


def changed_bare_names(
    prior: ResolutionResult,
    changed_set: set[str],
    deleted: set[str],
    file_facts: Mapping[str, FileFacts],
) -> set[str]:
    """Collect bare definition names defined in ``changed_set`` (before or after edit)."""
    names: set[str] = set()
    for group, targets in prior.candidate_targets.items():
        if any(f in changed_set for _qn, f in targets):
            names.add(group.split(":", 1)[1])
    for f in changed_set - deleted:
        for defn in file_facts[f].definitions:
            if defn.kind != "module":
                names.add(defn.name)
    return names


def resolve_domain_flags(
    changed_set: set[str],
    deleted: set[str],
    all_py: bool,
    all_ts: bool,
    prior_res: ResolutionResult,
    old_flags: dict[str, int],
    file_facts: Mapping[str, FileFacts],
) -> tuple[bool, bool, bool]:
    """Return ``(need_fastapi, need_nextjs, need_db)`` for ``changed_set``."""
    old_union = 0
    new_union = 0
    for f in changed_set:
        old_union |= old_flags.get(f, 0)
        if f not in deleted:
            new_union |= compute_facts_flags(f, file_facts[f])
    both = old_union | new_union
    need_fastapi = all_py and (
        bool(both & (FLAG_CONTRACTS | FLAG_FASTAPI))
        or any(k[0] in changed_set for k in prior_res.resolved_routes)
    )
    return need_fastapi, all_ts, bool(both & FLAG_DB)


def update_ownership(
    prior: OwnershipIndex,
    scoped_facts: Mapping[str, FileFacts],
    deleted: set[str],
    need_fastapi: bool,
    need_nextjs: bool,
    repo_root: Path,
) -> OwnershipIndex:
    """Update ``OwnershipIndex`` for scoped incremental edits without losing backend roots."""
    if need_fastapi:
        return build_ownership_index(scoped_facts, repo_root)
    out = OwnershipIndex()
    out.file_service = {k: v for k, v in prior.file_service.items() if k not in deleted}
    out.service_roots = prior.service_roots
    out.frontend_service_hint = dict(prior.frontend_service_hint)
    out.frontend_rewrites = dict(prior.frontend_rewrites)
    if need_nextjs:
        rebuilt = build_ownership_index(scoped_facts, repo_root)
        out.frontend_root_of_file = dict(rebuilt.frontend_root_of_file)
        for rk, rv in rebuilt.frontend_rewrites.items():
            if rv:
                out.frontend_rewrites[rk] = rv
        for hk, hv in rebuilt.frontend_service_hint.items():
            if hv:
                out.frontend_service_hint[hk] = hv
    else:
        out.frontend_root_of_file = {
            k: v for k, v in prior.frontend_root_of_file.items() if k not in deleted
        }
    return out
