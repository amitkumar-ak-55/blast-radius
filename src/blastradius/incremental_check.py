"""Graphless incremental contract check fast paths and 6-condition skip rules."""

from __future__ import annotations

from collections.abc import Mapping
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


def prepare_graphless_check_state(
    repo_root: Path,
    targets: set[str],
    load_head_source: Any,
    *,
    persist_cache: bool = True,
) -> GraphlessCheckState | None:
    """Build a graphless incremental check state from SQLite cache, or return None."""
    import shutil
    import subprocess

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
    git_bin = shutil.which("git")
    if git_bin is None:
        return None
    hc = subprocess.run(
        [git_bin, "-C", str(repo_root), "rev-parse", "HEAD"],
        stdin=subprocess.DEVNULL,
        capture_output=True, check=False, timeout=10,
    )
    if hc.returncode != 0 or (
        hc.stdout.decode("ascii", errors="ignore").strip() != head_meta.get("commit")
    ):
        return None

    prelisted_cfg: list[Path] = []
    raw_sources: dict[str, bytes] = {}
    with TRACE.stage("source_hashing"):
        current_hashes, path_map, _ = collect_current_file_states(
            repo_root, bytes_out=raw_sources, known_hashes=base_hashes,
            config_paths_out=prelisted_cfg,
        )
    with TRACE.stage("configuration_hashing"):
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
    has_fastapi_const_risk = any(fl & FLAG_FASTAPI for fl in head_flags.values()) and any(
        curr_facts[f].assignments or base_facts[f].assignments
        for f in changed
        if f in curr_facts and f in base_facts
    )
    skip_eligible = (
        not has_fastapi_const_risk
        and can_skip_reverse_consumers(
            changed, deleted, prior_config_matches, head_flags, curr_facts, base_facts
        )
        and all(
            [(ep.protocol, ep.role, ep.method, ep.path) for ep in curr_facts[f].contract_endpoints]
            == [
                (ep.protocol, ep.role, ep.method, ep.path)
                for ep in base_facts[f].contract_endpoints
            ]
            for f in changed
        )
    )
    all_py = all(f.endswith(".py") for f in (changed | deleted))
    no_special_py = (
        all_py
        and prior_config_matches
        and not deleted
        and len(changed) <= 50
        and all(f in base_facts and not is_special_file(f) for f in changed)
        and not any(
            (head_flags.get(f, 0) | compute_facts_flags(f, curr_facts[f]))
            & (FLAG_SYS_PATH | FLAG_REEXPORT)
            for f in changed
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
            for f in changed
        )
    )
    sig_only_py = (
        no_special_py
        and not fastapi_only
        and not has_fastapi_const_risk
        and all(py_consumer_bindings_compatible(curr_facts[f], base_facts[f]) for f in changed)
    )
    ts_exts = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
    no_special_ts = (
        not all_py
        and all(f.endswith(ts_exts) for f in (changed | deleted))
        and prior_config_matches
        and not deleted
        and len(changed) <= 50
        and all(f in base_facts and not is_special_file(f) for f in changed)
        and not any(
            (head_flags.get(f, 0) | compute_facts_flags(f, curr_facts[f]))
            & (FLAG_SYS_PATH | FLAG_REEXPORT)
            for f in changed
        )
    )
    ts_only_props = (
        no_special_ts
        and all(ts_graph_surface_unchanged(curr_facts[f], base_facts[f]) for f in changed)
    )
    ts_outgoing = (
        no_special_ts
        and not ts_only_props
        and all(ts_outgoing_surface_only(curr_facts[f], base_facts[f]) for f in changed)
    )

    fast_no_inc = skip_eligible or fastapi_only or sig_only_py or ts_only_props or ts_outgoing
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
            for f in changed
        ):
            curr_res = base_res
        else:
            curr_res = update_outgoing_state_for_changed(curr_facts, base_res, changed, repo_root)
    elif fastapi_only and not has_newly_resolved_import(base_res, changed, curr_facts, base_facts):
        curr_res = reconcile_fastapi_only(curr_facts, base_res, head_flags, changed, repo_root)
    elif sig_only_py and not has_newly_resolved_import(base_res, changed, curr_facts, base_facts):
        curr_res = base_res
    elif ts_only_props:
        curr_res = base_res
    elif ts_outgoing and not has_newly_resolved_import(base_res, changed, curr_facts, base_facts):
        curr_res = reconcile_ts_outgoing_only(curr_facts, base_res, changed, repo_root)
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
            )
        if inc is None:
            sqlite_facts.close()
            return None
        curr_res, curr_ownership, _ = inc

    base_sources: dict[str, str] = {}
    for rel in sorted(targets | changed | deleted):
        txt = load_head_source(repo_root, rel)
        if txt is not None:
            base_sources[rel] = txt
    return GraphlessCheckState(
        curr_facts=curr_facts, curr_res=curr_res, curr_ownership=curr_ownership,
        base_facts=base_facts, base_res=base_res, base_ownership=base_ownership,
        base_sources=base_sources, stale=stale, targets=targets | changed | deleted,
    )
