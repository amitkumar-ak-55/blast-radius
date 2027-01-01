"""Graphless incremental contract check fast paths and 6-condition skip rules."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from blastradius.cache import get_stale_files, load_resolved_snapshot
from blastradius.contract_fingerprints import (
    can_skip_reverse_consumers,
    fastapi_surface_unchanged,
    has_newly_resolved_import,
    has_unchanged_outgoing_surface,
    py_consumer_bindings_compatible,
    ts_graph_surface_unchanged,
    ts_outgoing_surface_only,
)
from blastradius.file_hashing import collect_config_hashes, collect_current_file_states
from blastradius.fingerprints import digest_pairs
from blastradius.incremental_outgoing import (
    reconcile_fastapi_only,
    reconcile_ts_outgoing_only,
    update_outgoing_state_for_changed,
)
from blastradius.incremental_resolver import resolve_incremental
from blastradius.incremental_scope import OverlayFactsMap as _OverlayFactsMap, is_special_file
from blastradius.sqlite_errors import CacheCorruptionError
from blastradius.indexer import FileFacts, parse_file
from blastradius.lazy_facts import (
    FLAG_ENV,
    FLAG_FASTAPI,
    FLAG_REEXPORT,
    FLAG_SYS_PATH,
    LazyFileFactsMap,
    compute_facts_flags,
)
from blastradius.resolver import ResolutionResult
from blastradius.service_ownership import OwnershipIndex
from blastradius.sqlite_cache import load_sqlite_head_meta, load_sqlite_index
from blastradius.performance_trace import TRACE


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
    known_config_files: frozenset[str] = frozenset()


def prepare_graphless_check_state(
    repo_root: Path,
    targets: set[str],
    load_head_source: Any,
    *,
    persist_cache: bool = True,
    status_verified: bool = False,
) -> GraphlessCheckState | None:
    """Build a graphless incremental check state from SQLite cache, or return None."""
    if not persist_cache:
        return None
    repo_root = repo_root.resolve()
    with TRACE.stage("cache_opening_and_index_metadata"):
        sq_idx = load_sqlite_index(repo_root)
    if sq_idx is None:
        return None
    prior_hashes, disk_warnings, disk_contracts, disk_stale, disk_flags, db_path = sq_idx
    head_meta = load_sqlite_head_meta(repo_root)
    if head_meta is None:
        return None
    base_hashes = head_meta.get("hashes")
    if not isinstance(base_hashes, dict):
        return None
    sqlite_diff = {
        k
        for k in (set(base_hashes) | set(prior_hashes))
        if base_hashes.get(k) != prior_hashes.get(k)
    }
    if len(sqlite_diff) > 50:
        return None
    from blastradius.git_exec import run_git_safe

    hc = run_git_safe(["-C", str(repo_root), "rev-parse", "HEAD"], timeout=10.0, text=False)
    if hc is None or hc.returncode != 0 or (
        hc.stdout.decode("ascii", errors="ignore").strip() != head_meta.get("commit")
    ):
        return None

    prelisted_cfg: list[Path] = []
    raw_sources: dict[str, bytes] = {}
    dirty_targets = set(targets) if status_verified else None
    with TRACE.stage("source_hashing"):
        current_hashes, path_map, _ = collect_current_file_states(
            repo_root,
            bytes_out=raw_sources,
            known_hashes=base_hashes,
            config_paths_out=prelisted_cfg,
            dirty_targets=dirty_targets,
        )
    with TRACE.stage("configuration_hashing"):
        cached_cfg_hashes = head_meta.get("config_hashes")
        if (
            dirty_targets is not None
            and isinstance(cached_cfg_hashes, dict)
            and len(base_hashes) > 200
            and not any(
                t.rsplit("/", 1)[-1] in ("package.json", "pyproject.toml", "Dockerfile")
                or t.rsplit("/", 1)[-1].startswith(
                    ("Dockerfile.", "tsconfig", "jsconfig", "vite.config.", "next.config.")
                )
                for t in dirty_targets
            )
        ):
            current_config_hashes = {str(k): str(v) for k, v in cached_cfg_hashes.items()}
        else:
            current_config_hashes = collect_config_hashes(
                repo_root, prelisted_configs=prelisted_cfg or None
            )
    config_digest = digest_pairs(current_config_hashes.items())
    prior_config_matches = head_meta.get("config_digest") == config_digest
    changed, deleted = get_stale_files(base_hashes, current_hashes)
    if not changed and not deleted:
        return None

    sqlite_facts = LazyFileFactsMap(
        prior_hashes, disk_warnings, db_path,
        contract_files=disk_contracts, file_flags=disk_flags, repo_root=repo_root,
    )
    with ExitStack() as _ro_stack:
        _ro_stack.enter_context(sqlite_facts.scoped_ro())
        return _prepare_graphless_with_facts(
            repo_root, targets, load_head_source,
            sqlite_facts=sqlite_facts, head_meta=head_meta, base_hashes=base_hashes,
            sqlite_diff=sqlite_diff, disk_stale=disk_stale, disk_flags=disk_flags,
            current_hashes=current_hashes, path_map=path_map, raw_sources=raw_sources,
            current_config_hashes=current_config_hashes, config_digest=config_digest,
            prior_config_matches=prior_config_matches, changed=changed, deleted=deleted,
        )


def _prepare_graphless_with_facts(
    repo_root: Path,
    targets: set[str],
    load_head_source: Any,
    *,
    sqlite_facts: LazyFileFactsMap,
    head_meta: dict[str, Any],
    base_hashes: dict[str, str],
    sqlite_diff: set[str],
    disk_stale: dict[str, str],
    disk_flags: dict[str, int],
    current_hashes: dict[str, str],
    path_map: dict[str, Path],
    raw_sources: dict[str, bytes],
    current_config_hashes: dict[str, str],
    config_digest: str,
    prior_config_matches: bool,
    changed: set[str],
    deleted: set[str],
) -> GraphlessCheckState | None:
    facts_digest = digest_pairs(base_hashes.items())
    base_overrides: dict[str, FileFacts] = {}
    base_deleted: set[str] = set()
    head_flags = dict(disk_flags)
    with TRACE.stage("snapshot_restoration_and_baseline_facts"):
      for rel in sorted(sqlite_diff):
        if rel not in base_hashes:
            base_deleted.add(rel)
            head_flags.pop(rel, None)
            continue
        htxt = load_head_source(repo_root, rel)
        if htxt is None:
            sqlite_facts.close()
            return None
        bp = parse_file(repo_root / rel, repo_root, raw_bytes=htxt.encode("utf-8"))
        base_overrides[rel] = bp
        head_flags[rel] = compute_facts_flags(rel, bp)
    base_facts: Mapping[str, FileFacts] = (
        _OverlayFactsMap(sqlite_facts, base_overrides, base_deleted)
        if sqlite_diff
        else sqlite_facts
    )
    overrides: dict[str, FileFacts] = {}
    stale: list[dict[str, str]] = [
        {"file": rel, "error": err}
        for rel, err in sorted(disk_stale.items())
        if rel not in changed
        and rel not in deleted
        and rel not in sqlite_diff
        and rel in current_hashes
    ]
    for rel in sorted(sqlite_diff - changed - deleted):
        b_over = base_overrides.get(rel)
        if b_over is not None and b_over.parse_status == "parse_error_stale":
            stale.append({"file": rel, "error": b_over.parse_error or f"syntax error in {rel}"})
    with TRACE.stage("changed_file_parsing"):
      for rel in sorted(changed):
          fpath = path_map.get(rel, repo_root / rel)
          parsed = parse_file(fpath, repo_root, raw_bytes=raw_sources.get(rel))
          if parsed.parse_status == "parse_error_stale":
              stale.append({"file": rel, "error": parsed.parse_error or f"syntax error in {rel}"})
          overrides[rel] = parsed
    stale.sort(key=lambda s: s["file"])
    merged_overrides = {**base_overrides, **overrides}
    curr_overrides = {k: v for k, v in merged_overrides.items() if k not in deleted}
    curr_deleted = (base_deleted - changed) | deleted
    curr_facts = _OverlayFactsMap(sqlite_facts, curr_overrides, curr_deleted)

    facts_digest = digest_pairs(base_hashes.items())
    ts_exts = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
    code_changed = {
        f
        for f in changed
        if f.endswith(".py")
        or f.endswith(ts_exts)
        or f.endswith(".prisma")
        or f in current_config_hashes
        or is_special_file(f)
    }
    code_deleted = {
        f
        for f in deleted
        if f.endswith(".py")
        or f.endswith(ts_exts)
        or f.endswith(".prisma")
        or f in current_config_hashes
        or is_special_file(f)
    }
    def _is_test_py(rel: str) -> bool:
        name = rel.rsplit("/", 1)[-1]
        return (
            "/tests/" in rel
            or rel.startswith("tests/")
            or name.startswith("test_")
            or name == "conftest.py"
        )

    def _non_router_assignments(facts_obj: FileFacts) -> list[tuple[str, str]]:
        return [
            (a.name, a.value_source)
            for a in facts_obj.assignments
            if not (a.value_source or "").lstrip().startswith(("APIRouter(", "FastAPI("))
        ]

    has_fastapi_const_risk = any(fl & FLAG_FASTAPI for fl in head_flags.values()) and any(
        _non_router_assignments(curr_facts[f]) != _non_router_assignments(base_facts[f])
        for f in code_changed
        if f.endswith(".py") and not _is_test_py(f) and f in curr_facts and f in base_facts
    )
    skip_eligible = (
        not has_fastapi_const_risk
        and can_skip_reverse_consumers(
            code_changed, code_deleted, prior_config_matches, head_flags, curr_facts, base_facts
        )
        and all(
            [(ep.protocol, ep.role, ep.method, ep.path) for ep in curr_facts[f].contract_endpoints]
            == [
                (ep.protocol, ep.role, ep.method, ep.path)
                for ep in base_facts[f].contract_endpoints
            ]
            for f in code_changed
        )
    )
    all_py = bool(code_changed | code_deleted) and all(
        f.endswith(".py") for f in (code_changed | code_deleted)
    )
    no_special_py = (
        all_py
        and prior_config_matches
        and not code_deleted
        and len(code_changed) <= 50
        and all(f in base_facts and not is_special_file(f) for f in code_changed)
        and not any(
            (head_flags.get(f, 0) | compute_facts_flags(f, curr_facts[f]))
            & (FLAG_SYS_PATH | FLAG_REEXPORT)
            for f in code_changed
        )
    )
    fastapi_only = (
        no_special_py
        and any(
            not fastapi_surface_unchanged(curr_facts[f], base_facts[f])
            or curr_facts[f].pydantic_models != base_facts[f].pydantic_models
            or (
                ((head_flags.get(f, 0) | compute_facts_flags(f, curr_facts[f])) & FLAG_ENV)
                and curr_facts[f].env_refs != base_facts[f].env_refs
            )
            for f in code_changed
        )
    )
    sig_only_py = (
        no_special_py
        and not fastapi_only
        and not has_fastapi_const_risk
        and all(
            py_consumer_bindings_compatible(curr_facts[f], base_facts[f]) for f in code_changed
        )
    )
    no_special_ts = (
        not all_py
        and bool(code_changed | code_deleted)
        and all(f.endswith(ts_exts) for f in (code_changed | code_deleted))
        and prior_config_matches
        and not code_deleted
        and len(code_changed) <= 50
        and all(f in base_facts and not is_special_file(f) for f in code_changed)
        and not any(
            (head_flags.get(f, 0) | compute_facts_flags(f, curr_facts[f]))
            & (FLAG_SYS_PATH | FLAG_REEXPORT)
            for f in code_changed
        )
    )
    ts_only_props = (
        no_special_ts
        and all(ts_graph_surface_unchanged(curr_facts[f], base_facts[f]) for f in code_changed)
    )
    ts_outgoing = (
        no_special_ts
        and not ts_only_props
        and all(ts_outgoing_surface_only(curr_facts[f], base_facts[f]) for f in code_changed)
    )

    mixed_http_only = (
        prior_config_matches
        and not code_deleted
        and len(code_changed) <= 50
        and any(f.endswith(".py") for f in code_changed)
        and any(f.endswith(ts_exts) for f in code_changed)
        and all(f.endswith(".py") or f.endswith(ts_exts) for f in code_changed)
        and all(f in base_facts and not is_special_file(f) for f in code_changed)
        and not any(
            (head_flags.get(f, 0) | compute_facts_flags(f, curr_facts[f]))
            & (FLAG_SYS_PATH | FLAG_REEXPORT)
            for f in code_changed
        )
        and not has_fastapi_const_risk
        and all(
            (
                py_consumer_bindings_compatible(curr_facts[f], base_facts[f])
                and curr_facts[f].pydantic_models == base_facts[f].pydantic_models
                and not (
                    ((head_flags.get(f, 0) | compute_facts_flags(f, curr_facts[f])) & FLAG_ENV)
                    and curr_facts[f].env_refs != base_facts[f].env_refs
                )
            )
            if f.endswith(".py")
            else (
                ts_graph_surface_unchanged(curr_facts[f], base_facts[f])
                or ts_outgoing_surface_only(curr_facts[f], base_facts[f])
            )
            for f in code_changed
        )
    )

    fast_no_inc = (
        skip_eligible
        or fastapi_only
        or sig_only_py
        or ts_only_props
        or ts_outgoing
        or mixed_http_only
    )
    with TRACE.stage("resolved_snapshot_restoration"):
        try:
            loaded_base = load_resolved_snapshot(
                repo_root,
                facts_digest,
                config_digest,
                baseline=True,
                return_prebuilt=fast_no_inc,
                skip_edges=fast_no_inc,
            )
        except CacheCorruptionError:
            sqlite_facts.close()
            return None
        if fast_no_inc:
            if not isinstance(loaded_base, tuple) or len(loaded_base) != 3:
                sqlite_facts.close()
                return None
            base_res, base_ownership, _ = loaded_base
        else:
            if not isinstance(loaded_base, tuple) or len(loaded_base) != 2:
                sqlite_facts.close()
                return None
            base_res, base_ownership = loaded_base

    curr_ownership = base_ownership
    if skip_eligible:
        if all(
            f in base_facts and has_unchanged_outgoing_surface(curr_facts[f], base_facts[f])
            for f in code_changed
        ):
            curr_res = base_res
        else:
            curr_res = update_outgoing_state_for_changed(
                curr_facts, base_res, code_changed, repo_root
            )
    elif fastapi_only and not has_newly_resolved_import(
        base_res, code_changed, curr_facts, base_facts
    ):
        curr_res = reconcile_fastapi_only(
            curr_facts,
            base_res,
            head_flags,
            code_changed,
            repo_root,
            known_config_files=current_config_hashes,
        )
    elif sig_only_py and not has_newly_resolved_import(
        base_res, code_changed, curr_facts, base_facts
    ):
        curr_res = base_res
    elif ts_only_props:
        curr_res = base_res
    elif ts_outgoing and not has_newly_resolved_import(
        base_res, code_changed, curr_facts, base_facts
    ):
        curr_res = reconcile_ts_outgoing_only(
            curr_facts,
            base_res,
            code_changed,
            repo_root,
            known_config_files=current_config_hashes,
        )
    elif mixed_http_only and not has_newly_resolved_import(
        base_res, code_changed, curr_facts, base_facts
    ):
        py_changed = {f for f in code_changed if f.endswith(".py")}
        ts_changed = {f for f in code_changed if f.endswith(ts_exts)}
        step_res = base_res
        if any(not fastapi_surface_unchanged(curr_facts[f], base_facts[f]) for f in py_changed):
            step_res = reconcile_fastapi_only(
                curr_facts,
                step_res,
                head_flags,
                py_changed,
                repo_root,
                known_config_files=current_config_hashes,
                allow_pydantic_env_unchanged=True,
            )
        if ts_changed:
            step_res = reconcile_ts_outgoing_only(
                curr_facts,
                step_res,
                ts_changed,
                repo_root,
                known_config_files=current_config_hashes,
            )
        curr_res = step_res
    else:
        if fast_no_inc:
            loaded_full = load_resolved_snapshot(
                repo_root, facts_digest, config_digest, baseline=True
            )
            if not isinstance(loaded_full, tuple) or len(loaded_full) != 2:
                sqlite_facts.close()
                return None
            base_res, base_ownership = loaded_full
            curr_ownership = base_ownership
        with TRACE.stage("incremental_resolution"):
            inc = resolve_incremental(
                repo_root, curr_facts, base_res, base_ownership, None,
                changed, deleted, current_hashes, head_flags,
                prior_config_matches=prior_config_matches,
                known_config_files=set(current_config_hashes),
            )
        if inc is None:
            sqlite_facts.close()
            return None
        curr_res, curr_ownership, _ = inc

    to_fetch = sorted(targets | changed | deleted)
    if (
        getattr(load_head_source, "__name__", "") == "_load_git_head_source"
        and len(to_fetch) > 1
    ):
        from blastradius.repo_contract_checks import _load_git_head_sources

        base_sources = _load_git_head_sources(repo_root, to_fetch)
    else:
        base_sources = {}
        for rel in to_fetch:
            txt = load_head_source(repo_root, rel)
            if txt is not None:
                base_sources[rel] = txt
    return GraphlessCheckState(
        curr_facts=curr_facts, curr_res=curr_res, curr_ownership=curr_ownership,
        base_facts=base_facts, base_res=base_res, base_ownership=base_ownership,
        base_sources=base_sources, stale=stale, targets=targets | changed | deleted,
        known_config_files=frozenset(current_config_hashes),
    )
