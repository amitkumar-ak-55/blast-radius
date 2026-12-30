"""Scope expansion, candidate target delta, and ownership helpers for incremental resolve."""

from __future__ import annotations

import posixpath
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from blastradius.extractors.nextjs_proxy import parse_app_router_catchall
from blastradius.indexer import FileFacts, module_path_for_file
from blastradius.lazy_facts import (
    FLAG_CONTRACTS,
    FLAG_DB,
    FLAG_ENV,
    FLAG_FASTAPI,
    FLAG_REEXPORT,
    FLAG_STRUCTURED,
    FLAG_SYS_PATH,
    LazyFileFactsMap,
    compute_facts_flags,
)
from blastradius.resolver import (
    TS_EXTENSIONS,
    ResolutionResult,
    _language_family,
    _resolve_relative_import,
    _resolve_ts_module_file,
)
from blastradius.service_ownership import (
    OwnershipIndex,
    build_ownership_index,
    recorroborate_rewrites,
)

DISQUALIFYING_FLAGS = FLAG_SYS_PATH | FLAG_REEXPORT | FLAG_STRUCTURED
ALL_TS_EXTENSIONS: tuple[str, ...] = (*TS_EXTENSIONS, ".mjs", ".cjs", ".d.ts")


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
    ts_configs: list[Any] | None = None,
    py_scoped_roots: list[tuple[str, str]] | None = None,
    *,
    max_depth: int | None = None,
) -> set[str]:
    """Transitively collect imported files (plus package ``__init__.py``) from ``seeds``."""
    needed = {s for s in seeds if s in current_hashes}
    frontier = sorted(needed)
    ts_cfgs = ts_configs or []
    ts_exts = (
        "",
        *TS_EXTENSIONS,
        ".mjs",
        ".cjs",
        *(f"/index{e}" for e in (*TS_EXTENSIONS, ".mjs", ".cjs")),
    )
    ts_mod_cache: dict[tuple[str, str], str | None] = {}
    depth = 0
    while frontier:
        if max_depth is not None and depth >= max_depth:
            break
        depth += 1
        if hasattr(file_facts, "prefetch"):
            file_facts.prefetch(frontier)
        nxt: list[str] = []
        for src in frontier:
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
                    if cand_mod and py_scoped_roots:
                        rel_mod = cand_mod.replace(".", "/")
                        for root_rel, scope_dir in py_scoped_roots:
                            if scope_dir != "." and not (
                                src == scope_dir or src.startswith(scope_dir + "/")
                            ):
                                continue
                            base_p = rel_mod if root_rel == "." else f"{root_rel}/{rel_mod}"
                            for cand in (f"{base_p}.py", f"{base_p}/__init__.py"):
                                if cand in current_hashes and cand not in needed:
                                    needed.add(cand)
                                    nxt.append(cand)
                    parts = (cand_mod or "").split(".")
                    for i in range(1, len(parts) + 1):
                        pkg_init = "/".join(parts[:i]) + "/__init__.py"
                        for p_cand in (pkg_init, f"src/{pkg_init}"):
                            if p_cand in current_hashes and p_cand not in needed:
                                needed.add(p_cand)
                                nxt.append(p_cand)
                        if py_scoped_roots:
                            for root_rel, scope_dir in py_scoped_roots:
                                if scope_dir != "." and not (
                                    src == scope_dir or src.startswith(scope_dir + "/")
                                ):
                                    continue
                                sc_init = pkg_init if root_rel == "." else f"{root_rel}/{pkg_init}"
                                if sc_init in current_hashes and sc_init not in needed:
                                    needed.add(sc_init)
                                    nxt.append(sc_init)
                elif mod.startswith("."):
                    raw = f"{src_dir}/{mod}" if src_dir else mod
                    norm_base = posixpath.normpath(raw)
                    if norm_base == ".." or norm_base.startswith("../"):
                        continue
                    for ext in ts_exts:
                        cand = f"{norm_base}{ext}"
                        if cand in current_hashes and cand not in needed:
                            needed.add(cand)
                            nxt.append(cand)
                elif ts_cfgs:
                    from typing import cast

                    from blastradius.indexer import FileFacts

                    ck = (src_dir, mod)
                    if ck not in ts_mod_cache:
                        ts_mod_cache[ck] = _resolve_ts_module_file(
                            src, mod, cast(Mapping[str, FileFacts], current_hashes), ts_cfgs
                        )
                    tgt = ts_mod_cache[ck]
                    if tgt is not None and tgt not in needed:
                        needed.add(tgt)
                        nxt.append(tgt)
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
    recompute_files: set[str] | None = None,
) -> tuple[bool, bool, bool]:
    """Return ``(need_fastapi, need_nextjs, need_db)`` for ``changed_set``."""
    scope_files = changed_set | (recompute_files or set())
    old_union = 0
    new_union = 0
    for f in scope_files:
        old_union |= old_flags.get(f, 0)
        if f not in deleted and f in file_facts:
            new_union |= compute_facts_flags(f, file_facts[f])
    both = old_union | new_union
    need_fa = all_py and (
        bool(both & (FLAG_CONTRACTS | FLAG_FASTAPI | FLAG_ENV))
        or any(k[0] in scope_files for k in prior_res.resolved_routes)
        or any(
            e.target_file in scope_files
            and (old_flags.get(e.source_file, 0) & (FLAG_CONTRACTS | FLAG_FASTAPI))
            for e in prior_res.edges[: (prior_res.fastapi_edge_range or (0, 0))[1]]
        )
    )
    need_db = bool(both & FLAG_DB) or any(
        e.target_file in scope_files and (old_flags.get(e.source_file, 0) & FLAG_DB)
        for e in prior_res.edges[: (prior_res.db_edge_range or (0, 0))[1]]
    )
    return need_fa, all_ts, need_db


def update_ownership(
    prior: OwnershipIndex,
    scoped_facts: Mapping[str, FileFacts],
    deleted: set[str],
    need_fastapi: bool,
    need_nextjs: bool,
    repo_root: Path,
) -> OwnershipIndex:
    """Update ``OwnershipIndex`` for scoped edits without losing cross-domain provenance."""
    out = OwnershipIndex()
    rebuilt = (
        build_ownership_index(scoped_facts, repo_root) if (need_fastapi or need_nextjs) else None
    )
    if need_fastapi and rebuilt is not None:
        out.file_service = {
            **{
                k: v
                for k, v in prior.file_service.items()
                if k not in scoped_facts and k not in deleted
            },
            **rebuilt.file_service,
        }
        out.service_roots = frozenset(out.file_service.values())
    else:
        out.file_service = {k: v for k, v in prior.file_service.items() if k not in deleted}
        out.service_roots = frozenset(out.file_service.values())

    if need_nextjs and rebuilt is not None:
        out.frontend_root_of_file = {
            **{k: v for k, v in prior.frontend_root_of_file.items() if k not in deleted},
            **rebuilt.frontend_root_of_file,
        }
        merged_rules = dict(prior.frontend_rewrites)
        for rk, rv in rebuilt.frontend_rewrites.items():
            if rv:
                merged_rules[rk] = rv
        out.frontend_rewrites, out.frontend_service_hint = recorroborate_rewrites(
            merged_rules, out.file_service, repo_root
        )
    elif need_fastapi:
        out.frontend_root_of_file = {
            k: v for k, v in prior.frontend_root_of_file.items() if k not in deleted
        }
        out.frontend_rewrites, hints = recorroborate_rewrites(
            prior.frontend_rewrites, out.file_service, repo_root
        )
        out.frontend_service_hint = hints or dict(prior.frontend_service_hint)
    else:
        out.frontend_root_of_file = {
            k: v for k, v in prior.frontend_root_of_file.items() if k not in deleted
        }
        out.frontend_rewrites = dict(prior.frontend_rewrites)
        out.frontend_service_hint = dict(prior.frontend_service_hint)
    return out


def prune_stale_reexports(
    prior_aliases: dict[str, str],
    new_reexports: dict[str, str],
    recompute_files: set[str],
    deleted: set[str],
    has_src_pkg: bool,
) -> dict[str, str]:
    """Prune stale aliases whose defining or target module was recomputed/deleted."""
    drop_mods: set[str] = set()
    for p in recompute_files | deleted:
        mp = module_path_for_file(p)
        drop_mods.add(mp)
        if not has_src_pkg and mp.startswith("src."):
            drop_mods.add(mp[4:])
    drop_prefixes = tuple(f"{m}." for m in drop_mods if m)

    def _matches(qn: str) -> bool:
        return qn in drop_mods or qn.startswith(drop_prefixes)

    kept = {
        ak: tk
        for ak, tk in prior_aliases.items()
        if not _matches(ak) and not _matches(tk)
    }
    kept.update(new_reexports)
    return kept


class OverlayFactsMap(Mapping[str, FileFacts]):
    """Copy-on-write lazy mapping over ``LazyFileFactsMap`` supporting flag/contract queries."""

    def __init__(
        self, base: Mapping[str, FileFacts], overrides: dict[str, FileFacts], deleted: set[str]
    ) -> None:
        self._base = base
        self._overrides = overrides
        self._deleted = deleted
        self._keys = (set(base) - deleted) | set(overrides)

    def __getitem__(self, key: str) -> FileFacts:
        if key in self._deleted:
            raise KeyError(key)
        if key in self._overrides:
            return self._overrides[key]
        return self._base[key]

    def __iter__(self) -> Iterator[str]:
        return iter(sorted(self._keys))

    def __len__(self) -> int:
        return len(self._keys)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key in self._keys

    def prefetch(self, keys: Any) -> None:
        """Forward batch prefetch to underlying ``LazyFileFactsMap``."""
        if hasattr(self._base, "prefetch"):
            self._base.prefetch(
                k for k in keys if k not in self._deleted and k not in self._overrides
            )

    def close(self) -> None:
        """Close any underlying lazy fact resources."""
        if hasattr(self._base, "close"):
            self._base.close()

    def scoped_ro(self) -> Any:
        """Forward scoped RO connection context to underlying ``LazyFileFactsMap``."""
        from contextlib import nullcontext

        if hasattr(self._base, "scoped_ro"):
            return self._base.scoped_ro()
        return nullcontext(self)

    def files_with_contracts(self) -> set[str]:
        base_c = (
            set(self._base.files_with_contracts())
            if isinstance(self._base, LazyFileFactsMap)
            else set(self._base)
        )
        out = (base_c - self._deleted) - set(self._overrides)
        for p, f in self._overrides.items():
            if p not in self._deleted and f.contract_endpoints:
                out.add(p)
        return out

    def files_with_flag(self, mask: int) -> set[str]:
        base_f = (
            set(self._base.files_with_flag(mask))
            if isinstance(self._base, LazyFileFactsMap)
            else set(self._base)
        )
        out = (base_f - self._deleted) - set(self._overrides)
        for p, f in self._overrides.items():
            if p not in self._deleted and (compute_facts_flags(p, f) & mask):
                out.add(p)
        return out
