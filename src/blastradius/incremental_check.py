"""Graphless incremental contract check fast paths and 6-condition skip rules."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from blastradius.cache import get_stale_files, load_resolved_snapshot
from blastradius.contract_fingerprints import can_skip_reverse_consumers
from blastradius.extractors.fastapi_resolver import resolve_fastapi_pydantic
from blastradius.file_hashing import collect_config_hashes, collect_current_file_states
from blastradius.fingerprints import digest_pairs
from blastradius.incremental_resolver import resolve_incremental
from blastradius.incremental_scope import is_special_file
from blastradius.indexer import FileFacts, module_path_for_file, parse_file
from blastradius.lazy_facts import (
    FLAG_CONTRACTS,
    FLAG_FASTAPI,
    FLAG_REEXPORT,
    FLAG_SYS_PATH,
    LazyFileFactsMap,
    compute_facts_flags,
)
from blastradius.python_roots import build_contexts, context_for_file
from blastradius.resolver import (
    ResolutionResult,
    _build_import_map,
    _build_indexes,
    _resolve_module_in_context,
    _resolve_relative_import,
    _resolve_symbol_ref,
    _resolve_ts_module_file,
)
from blastradius.service_ownership import OwnershipIndex
from blastradius.sqlite_cache import load_sqlite_head_meta, load_sqlite_index


@dataclass(frozen=True)
class GraphlessCheckState:
    """In-memory state for graphless ``run_repo_contract_checks``."""

    curr_facts: Mapping[str, FileFacts]
    curr_res: ResolutionResult
    curr_ownership: OwnershipIndex
    base_facts: Mapping[str, FileFacts]
    base_res: ResolutionResult
    base_ownership: OwnershipIndex
    base_sources: dict[str, str]
    stale: list[dict[str, str]]
    targets: set[str]


class _OverlayFactsMap(Mapping[str, FileFacts]):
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

    def __iter__(self) -> Any:
        return iter(sorted(self._keys))

    def __len__(self) -> int:
        return len(self._keys)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key in self._keys

    def files_with_contracts(self) -> set[str]:
        base_c = (
            set(self._base.files_with_contracts())
            if hasattr(self._base, "files_with_contracts")
            else set(self._base)
        )
        out = (base_c - self._deleted) - set(self._overrides)
        for p, f in self._overrides.items():
            if p not in self._deleted and f.contract_endpoints:
                out.add(p)
        return out


def _reconcile_fastapi_only(
    curr_facts: Mapping[str, FileFacts],
    prior_res: ResolutionResult,
    disk_flags: dict[str, int],
    changed: set[str],
    repo_root: Path,
) -> ResolutionResult:
    """Re-resolve FastAPI routes on flagged Python files while reusing cached TS/HTTP traces."""
    fp_files: dict[str, FileFacts] = {}
    for rel, fl in disk_flags.items():
        if rel.endswith(".py") and (fl & (FLAG_FASTAPI | FLAG_CONTRACTS)) and rel in curr_facts:
            fp_files[rel] = curr_facts[rel]
    for rel in changed:
        if rel.endswith(".py") and rel in curr_facts:
            fp_files[rel] = curr_facts[rel]
    module_index, qualified_index, _ = _build_indexes(fp_files)
    class_bases = {
        defn.qualified_name: list(defn.base_classes)
        for facts in fp_files.values()
        for defn in facts.definitions
        if defn.base_classes
    }
    contexts = build_contexts(repo_root, fp_files)
    import_map, reexport_aliases, _ = _build_import_map(
        fp_files,
        module_index,
        qualified_index,
        repo_root=repo_root,
        contexts=contexts,
        ts_configs=[],
    )

    def _sym_res(expr: str, f: str) -> tuple[str, str, str] | None:
        return _resolve_symbol_ref(
            expr, import_map.get(f, {}), qualified_index, reexport_aliases,
            module_index, module_path_for_file(f), source_file=f, file_facts=fp_files,
        )

    fp_res = resolve_fastapi_pydantic(
        file_facts=fp_files,
        import_map=import_map,
        module_index=module_index,
        class_bases=class_bases,
        resolve_symbol=_sym_res,
        resolve_rel_mod=_resolve_relative_import,
        resolve_module=lambda f, mod: _resolve_module_in_context(
            context_for_file(f, contexts), mod, fp_files, module_index
        ),
    )
    return replace(
        prior_res,
        resolved_routes=fp_res.resolved_routes,
        pydantic_models=fp_res.pydantic_models,
        pydantic_models_by_key={
            k: fp_res.pydantic_models.get(v.model_symbol, v)
            for k, v in prior_res.pydantic_models_by_key.items()
        },
    )


def _update_ts_http_traces_only(
    curr_facts: Mapping[str, FileFacts],
    prior_res: ResolutionResult,
    changed: set[str],
    repo_root: Path,
) -> ResolutionResult:
    """Re-trace HTTP wrapper calls only for changed TS/JS files when safe."""
    from blastradius.http_wrapper_trace import trace_http_wrapper_calls

    changed_ts = {f: curr_facts[f] for f in changed if not f.endswith(".py") and f in curr_facts}
    if not changed_ts:
        return prior_res
    new_traces = trace_http_wrapper_calls(
        changed_ts,
        lambda sf, mod: _resolve_ts_module_file(sf, mod, curr_facts, []),
        repo_root=repo_root,
    )
    kept_traces = tuple(t for t in prior_res.traced_http_calls if t.file not in changed_ts)
    return replace(prior_res, traced_http_calls=kept_traces + tuple(new_traces))


def _defs_unchanged(cf: FileFacts, bf: FileFacts) -> bool:
    return [
        [
            d.name, d.qualified_name, d.kind, d.signature, list(d.decorators),
            dict(d.parameter_annotations), d.return_annotation, list(d.base_classes),
        ]
        for d in cf.definitions
    ] == [
        [
            d.name, d.qualified_name, d.kind, d.signature, list(d.decorators),
            dict(d.parameter_annotations), d.return_annotation, list(d.base_classes),
        ]
        for d in bf.definitions
    ]


def prepare_graphless_check_state(
    repo_root: Path,
    targets: set[str],
    load_head_source: Any,
) -> GraphlessCheckState | None:
    """Build a graphless incremental check state from SQLite cache, or return None."""
    import shutil
    import subprocess

    sq_idx = load_sqlite_index(repo_root)
    if sq_idx is None:
        return None
    prior_hashes, disk_warnings, disk_contracts, disk_stale, disk_flags, db_path = sq_idx
    head_meta = load_sqlite_head_meta(repo_root)
    if head_meta is None:
        return None
    base_hashes = head_meta.get("hashes")
    if not isinstance(base_hashes, dict) or base_hashes != prior_hashes:
        return None
    git_bin = shutil.which("git")
    if git_bin is None:
        return None
    hc = subprocess.run(
        [git_bin, "-C", str(repo_root), "rev-parse", "HEAD"],
        capture_output=True, check=False, timeout=10,
    )
    if hc.returncode != 0 or (
        hc.stdout.decode("ascii", errors="ignore").strip() != head_meta.get("commit")
    ):
        return None

    prelisted_cfg: list[Path] = []
    raw_sources: dict[str, bytes] = {}
    current_hashes, path_map, _ = collect_current_file_states(
        repo_root, bytes_out=raw_sources, known_hashes=prior_hashes, config_paths_out=prelisted_cfg
    )
    current_config_hashes = collect_config_hashes(
        repo_root, prelisted_configs=prelisted_cfg or None
    )
    config_digest = digest_pairs(current_config_hashes.items())
    prior_config_matches = head_meta.get("config_digest") == config_digest
    changed, deleted = get_stale_files(prior_hashes, current_hashes)
    if not changed and not deleted:
        return None

    base_facts = LazyFileFactsMap(
        prior_hashes, disk_warnings, db_path,
        contract_files=disk_contracts, file_flags=disk_flags, repo_root=repo_root,
    )
    overrides: dict[str, FileFacts] = {}
    stale: list[dict[str, str]] = []
    for rel in sorted(changed):
        fpath = path_map.get(rel, repo_root / rel)
        parsed = parse_file(fpath, repo_root, raw_bytes=raw_sources.get(rel))
        if parsed.parse_status == "parse_error_stale":
            stale.append({"file": rel, "error": parsed.parse_error or f"syntax error in {rel}"})
        overrides[rel] = parsed
    curr_facts = _OverlayFactsMap(base_facts, overrides, deleted)

    facts_digest = digest_pairs(prior_hashes.items())
    skip_eligible = can_skip_reverse_consumers(
        changed, deleted, prior_config_matches, disk_flags, curr_facts, base_facts
    )
    all_py = all(f.endswith(".py") for f in (changed | deleted))
    no_special_py = (
        all_py
        and prior_config_matches
        and not deleted
        and len(changed) <= 50
        and all(f in base_facts and not is_special_file(f) for f in changed)
        and not any(
            (disk_flags.get(f, 0) | compute_facts_flags(f, curr_facts[f]))
            & (FLAG_SYS_PATH | FLAG_REEXPORT)
            for f in changed
        )
    )
    fastapi_only = (
        no_special_py
        and all(_defs_unchanged(curr_facts[f], base_facts[f]) for f in changed)
        and any(
            (disk_flags.get(f, 0) | compute_facts_flags(f, curr_facts[f]))
            & (FLAG_FASTAPI | FLAG_CONTRACTS)
            for f in changed
        )
    )
    sig_only_py = (
        no_special_py
        and not fastapi_only
        and not any(
            (disk_flags.get(f, 0) | compute_facts_flags(f, curr_facts[f]))
            & (FLAG_FASTAPI | FLAG_CONTRACTS)
            for f in changed
        )
    )

    loaded_base = load_resolved_snapshot(
        repo_root,
        facts_digest,
        config_digest,
        baseline=True,
        skip_edges=fastapi_only,
    )
    if not isinstance(loaded_base, tuple) or len(loaded_base) != 2:
        base_facts.close()
        return None
    base_res, base_ownership = loaded_base

    curr_ownership = base_ownership
    if skip_eligible:
        curr_res = _update_ts_http_traces_only(curr_facts, base_res, changed, repo_root)
    elif fastapi_only:
        curr_res = _reconcile_fastapi_only(curr_facts, base_res, disk_flags, changed, repo_root)
    elif sig_only_py and not any(
        d.name not in {od.name for od in base_facts[f].definitions}
        and d.name in getattr(base_res, "unresolved_imports", {})
        for f in changed
        for d in curr_facts[f].definitions
    ):
        curr_res = base_res
    else:
        inc = resolve_incremental(
            repo_root, curr_facts, base_res, base_ownership, None,
            changed, deleted, current_hashes, disk_flags,
            prior_config_matches=prior_config_matches,
        )
        if inc is None:
            base_facts.close()
            return None
        curr_res, curr_ownership, _ = inc

    base_sources: dict[str, str] = {}
    for rel in sorted(targets | changed | deleted):
        txt = load_head_source(repo_root, rel)
        if txt is not None:
            base_sources[rel] = txt
    return GraphlessCheckState(
        curr_facts=curr_facts,
        curr_res=curr_res,
        curr_ownership=curr_ownership,
        base_facts=base_facts,
        base_res=base_res,
        base_ownership=base_ownership,
        base_sources=base_sources,
        stale=stale,
        targets=targets | changed | deleted,
    )
