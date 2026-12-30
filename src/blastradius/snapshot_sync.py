"""Fact delta indexing and LKG preservation helpers for ``snapshot_service``."""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from blastradius.cache import build_cache_entry, deserialize_file_facts
from blastradius.indexer import FileFacts, parse_file
from blastradius.performance_trace import TRACE
from blastradius.sqlite_cache import LazyFileFactsMap, compute_facts_flags


@dataclass
class SyncDeltaResult:
    """Result of reconciling unchanged cached facts and parsing changed files."""

    unchanged_hashes: dict[str, str]
    unchanged_warnings: dict[str, list[str]]
    unchanged_contracts: set[str]
    unchanged_flags: dict[str, int]
    preloaded_facts: dict[str, FileFacts]
    effective_hashes: dict[str, str]
    changed_to_save: dict[str, tuple[str, FileFacts]]
    new_cache_entries: dict[str, Any]
    stale_files: list[dict[str, str]]
    lkg_warnings: list[str]


def stale_error_message(facts: FileFacts, posix_path: str) -> str:
    """Return a concise diagnostic message for a parse_error_stale FileFacts."""
    return facts.parse_error or (
        facts.warnings[0] if facts.warnings else f"syntax error in {posix_path}"
    )


def _prior_valid_facts(
    posix_path: str,
    base_facts: Mapping[str, FileFacts],
    disk_entries: dict[str, Any],
    prior_hashes: dict[str, str],
) -> tuple[FileFacts | None, str | None]:
    prior_hash = prior_hashes.get(posix_path)
    if posix_path in base_facts and prior_hash:
        pf = base_facts[posix_path]
        if pf.parse_status == "ok":
            return pf, prior_hash
    entry = disk_entries.get(posix_path)
    if isinstance(entry, dict) and "facts" in entry and isinstance(entry.get("hash"), str):
        try:
            pf = deserialize_file_facts(entry["facts"])
            if pf.parse_status == "ok":
                return pf, str(entry["hash"])
        except (KeyError, TypeError, ValueError):
            return None, None
    return None, None


def sync_file_facts(
    repo_root: Path,
    current_hashes: dict[str, str],
    prior_hashes: dict[str, str],
    changed: set[str],
    base_facts: Mapping[str, FileFacts],
    disk_stale: dict[str, str],
    disk_entries: dict[str, Any],
    path_map: dict[str, Path],
    raw_sources: dict[str, bytes],
    *,
    use_sqlite: bool,
    pack: Callable[[str, FileFacts], dict[str, Any]],
) -> SyncDeltaResult:
    """Reconcile unchanged lazy metadata and parse only changed files."""
    unchanged_hashes: dict[str, str] = {}
    unchanged_warnings: dict[str, list[str]] = {}
    unchanged_contracts: set[str] = set()
    unchanged_flags: dict[str, int] = {}
    preloaded_facts: dict[str, FileFacts] = {}
    effective_hashes: dict[str, str] = {}
    changed_to_save: dict[str, tuple[str, FileFacts]] = {}
    new_cache_entries: dict[str, Any] = {}
    stale_files: list[dict[str, str]] = []
    lkg_warnings: list[str] = []

    for posix_path, file_hash in current_hashes.items():
        if posix_path in changed:
            continue
        eff_hash = prior_hashes.get(posix_path, file_hash)
        effective_hashes[posix_path] = eff_hash
        if isinstance(base_facts, LazyFileFactsMap):
            unchanged_hashes[posix_path] = eff_hash
            if posix_path in base_facts._loaded:
                facts = base_facts._loaded[posix_path]
                preloaded_facts[posix_path] = facts
                if facts.warnings:
                    unchanged_warnings[posix_path] = list(facts.warnings)
                unchanged_flags[posix_path] = compute_facts_flags(posix_path, facts)
                if facts.contract_endpoints:
                    unchanged_contracts.add(posix_path)
                if facts.parse_status == "parse_error_stale":
                    stale_files.append(
                        {"error": stale_error_message(facts, posix_path), "file": posix_path}
                    )
            else:
                if posix_path in base_facts._warnings:
                    unchanged_warnings[posix_path] = list(base_facts._warnings[posix_path])
                if posix_path in base_facts._file_flags:
                    unchanged_flags[posix_path] = base_facts._file_flags[posix_path]
                if (
                    base_facts._contract_files is not None
                    and posix_path in base_facts._contract_files
                ):
                    unchanged_contracts.add(posix_path)
            if posix_path in disk_stale:
                stale_files.append({"error": disk_stale[posix_path], "file": posix_path})
        elif posix_path in base_facts:
            facts = base_facts[posix_path]
            preloaded_facts[posix_path] = facts
            unchanged_hashes[posix_path] = eff_hash
            if facts.warnings:
                unchanged_warnings[posix_path] = list(facts.warnings)
            unchanged_flags[posix_path] = compute_facts_flags(posix_path, facts)
            if facts.contract_endpoints:
                unchanged_contracts.add(posix_path)
            if facts.parse_status == "parse_error_stale":
                stale_files.append(
                    {"error": stale_error_message(facts, posix_path), "file": posix_path}
                )
            if not use_sqlite:
                new_cache_entries[posix_path] = (
                    disk_entries.get(posix_path) or pack(eff_hash, facts)
                )
        else:
            changed.add(posix_path)

    if changed:
        print(f"[blastradius] indexing {len(changed)} file(s)...", file=sys.stderr)
        for posix_path in sorted(changed):
            if (fpath := path_map.get(posix_path)) is None:
                continue
            facts = parse_file(fpath, repo_root, raw_bytes=raw_sources.get(posix_path))
            if facts.parse_status == "parse_error_stale":
                prior_facts, prior_hash = _prior_valid_facts(
                    posix_path, base_facts, disk_entries, prior_hashes
                )
                err_msg = stale_error_message(facts, posix_path)
                if prior_facts is not None and prior_hash is not None:
                    preloaded_facts[posix_path] = prior_facts
                    effective_hashes[posix_path] = prior_hash
                    unchanged_hashes[posix_path] = prior_hash
                    if prior_facts.warnings:
                        unchanged_warnings[posix_path] = list(prior_facts.warnings)
                    unchanged_flags[posix_path] = compute_facts_flags(posix_path, prior_facts)
                    changed_to_save[posix_path] = (prior_hash, prior_facts)
                    if not use_sqlite:
                        new_cache_entries[posix_path] = pack(prior_hash, prior_facts)
                    stale_files.append({"error": err_msg, "file": posix_path})
                    lkg_warnings.append(
                        f"LKG cache preserved for {posix_path} due to parse error: {err_msg}"
                    )
                    continue
                stale_files.append({"error": err_msg, "file": posix_path})
            cur_hash = current_hashes[posix_path]
            preloaded_facts[posix_path] = facts
            effective_hashes[posix_path] = cur_hash
            unchanged_hashes[posix_path] = cur_hash
            if facts.warnings:
                unchanged_warnings[posix_path] = list(facts.warnings)
            unchanged_flags[posix_path] = compute_facts_flags(posix_path, facts)
            if facts.contract_endpoints:
                unchanged_contracts.add(posix_path)
            changed_to_save[posix_path] = (cur_hash, facts)
            if pack is not build_cache_entry:
                pack(cur_hash, facts)
            if not use_sqlite:
                new_cache_entries[posix_path] = pack(cur_hash, facts)

    stale_files.sort(key=lambda s: s["file"])
    return SyncDeltaResult(
        unchanged_hashes=unchanged_hashes,
        unchanged_warnings=unchanged_warnings,
        unchanged_contracts=unchanged_contracts,
        unchanged_flags=unchanged_flags,
        preloaded_facts=preloaded_facts,
        effective_hashes=effective_hashes,
        changed_to_save=changed_to_save,
        new_cache_entries=new_cache_entries,
        stale_files=stale_files,
        lkg_warnings=lkg_warnings,
    )


def try_build_from_prebuilt_or_inc(
    *,
    repo_root: Path,
    file_facts: Mapping[str, FileFacts],
    prior_hashes: dict[str, str],
    effective_hashes: dict[str, str],
    facts_digest: str,
    config_digest: str,
    changed: set[str],
    deleted: set[str],
    disk_flags: dict[str, int],
    prior_resolution: Any,
    prior_ownership: Any,
    prior_prebuilt: dict[str, Any] | None,
    prior_config_matches: bool,
    cache_write_ok: bool,
    build_graph_fn: Any,
    load_resolved_fn: Any,
    save_resolved_fn: Any,
    digest_fn: Any,
    resolve_inc_fn: Any,
    serialize_fn: Any,
    cached_graph: Any,
    save_delta_fn: Any,
    current_config_hashes: dict[str, str] | None = None,
) -> tuple[Any | None, bool]:
    """Load cached prebuilt graph or run incremental update, flagging corruption."""
    forced_corrupt = False
    try:
        from blastradius.sqlite_cache import load_sqlite_head_meta

        head_meta = load_sqlite_head_meta(repo_root)
        if (
            isinstance(head_meta, dict)
            and head_meta.get("facts_digest") == facts_digest
            and head_meta.get("config_digest") == config_digest
        ):
            head_loaded = load_resolved_fn(
                repo_root, facts_digest, config_digest,
                baseline=True, return_prebuilt=True, skip_edges=True,
            )
            if (
                isinstance(head_loaded, tuple)
                and len(head_loaded) == 3
                and isinstance(head_loaded[2], dict)
                and head_loaded[2].get("dependency_file_index_version") == 2
            ):
                if cache_write_ok:
                    save_delta_fn(
                        repo_root,
                        copy_slots_from=[
                            ("latest", "clean_head"),
                            ("latest_edges", "clean_head_edges"),
                        ],
                        expected_facts_digest=facts_digest,
                    )
                res, own, prebuilt = head_loaded
                return build_graph_fn(
                    res, file_facts, repo_root, ownership_index=own, prebuilt_graph=prebuilt
                ), False
        loaded = load_resolved_fn(
            repo_root, facts_digest, config_digest, return_prebuilt=True, skip_edges=True
        )
        if loaded is not None:
            res, own, prebuilt = loaded
            return build_graph_fn(
                res, file_facts, repo_root, ownership_index=own, prebuilt_graph=prebuilt
            ), False
        head_loaded = load_resolved_fn(
            repo_root, facts_digest, config_digest,
            baseline=True, return_prebuilt=True, skip_edges=True,
        )
        if head_loaded is not None:
            if cache_write_ok:
                save_delta_fn(
                    repo_root,
                    copy_slots_from=[
                        ("latest", "clean_head"),
                        ("latest_edges", "clean_head_edges"),
                    ],
                    expected_facts_digest=facts_digest,
                )
            res, own, prebuilt = head_loaded
            return build_graph_fn(
                res, file_facts, repo_root, ownership_index=own, prebuilt_graph=prebuilt
            ), False
        from blastradius.sqlite_cache import load_sqlite_head_meta

        head_meta = load_sqlite_head_meta(repo_root)
        inc_changed, inc_deleted, inc_prior_cfg = changed, deleted, prior_config_matches
        if (changed or deleted) and (
            prior_resolution is None or prior_prebuilt is None or not prior_resolution.edges
        ):
            hydrated = getattr(prior_resolution, "_hydrated_slot", None)
            p_loaded = load_resolved_fn(
                repo_root, digest_fn(prior_hashes.items()), config_digest, return_prebuilt=True,
                **({"hydrated_slot": hydrated} if hydrated else {}),
            )
            if p_loaded is not None:
                prior_resolution, prior_ownership, prior_prebuilt = p_loaded
        if (
            (prior_resolution is None or not prior_resolution.edges)
            and head_meta is not None
            and head_meta.get("config_digest") == config_digest
            and isinstance(head_meta.get("hashes"), dict)
            and isinstance(head_meta.get("facts_digest"), str)
        ):
            hh: dict[str, str] = head_meta["hashes"]
            d_chg = {
                p for p in effective_hashes
                if hh.get(p) != effective_hashes[p]
            }
            d_del = set(hh) - set(effective_hashes)
            if 0 < len(d_chg | d_del) <= 50:
                h_loaded = load_resolved_fn(
                    repo_root, head_meta["facts_digest"], config_digest,
                    baseline=True, return_prebuilt=True,
                )
                if h_loaded is not None:
                    prior_resolution, prior_ownership, prior_prebuilt = h_loaded
                    inc_changed, inc_deleted, inc_prior_cfg = d_chg, d_del, True
        if (
            head_meta is not None
            and head_meta.get("config_digest") == config_digest
            and head_meta.get("hashes") == effective_hashes
            and isinstance(head_meta.get("facts_digest"), str)
        ):
            clean_loaded = load_resolved_fn(
                repo_root, str(head_meta["facts_digest"]), config_digest,
                baseline=True, return_prebuilt=True, skip_edges=True,
            )
            if clean_loaded is not None:
                clean_res, clean_own, clean_prebuilt = clean_loaded
                return build_graph_fn(
                    clean_res, file_facts, repo_root,
                    ownership_index=clean_own, prebuilt_graph=clean_prebuilt,
                ), False
        if prior_prebuilt is None and cached_graph is not None:
            prior_prebuilt = serialize_fn(cached_graph)
        with TRACE.stage("incremental_resolution_attempt"):
            inc = (
                resolve_inc_fn(
                    repo_root, file_facts, prior_resolution, prior_ownership, prior_prebuilt,
                    inc_changed, inc_deleted, effective_hashes, disk_flags,
                    prior_config_matches=inc_prior_cfg,
                )
                if prior_resolution is not None and prior_ownership is not None
                else None
            )
        if inc is not None:
            res, own, updated_prebuilt = inc
            graph = build_graph_fn(
                res, file_facts, repo_root, ownership_index=own, prebuilt_graph=updated_prebuilt,
            )
            if isinstance(file_facts, LazyFileFactsMap) and file_facts._corrupt_detected:
                mat_facts = file_facts.materialize_all()
                re_facts = {p: (effective_hashes[p], mat_facts[p]) for p in mat_facts}
                save_delta_fn(
                    repo_root, changed_facts=re_facts, reset_all=True, facts_digest=facts_digest
                )
            if cache_write_ok and head_meta is None:
                pb = updated_prebuilt or serialize_fn(graph)
                save_resolved_fn(
                    repo_root, facts_digest, config_digest, res, graph._ownership_index,
                    prebuilt_graph=pb,
                    file_facts=file_facts,
                )
            return graph, False
        from blastradius.config_invalidation import try_scoped_config_or_proxy_refresh

        scoped_graph = try_scoped_config_or_proxy_refresh(
            repo_root=repo_root,
            file_facts=file_facts,
            effective_hashes=effective_hashes,
            disk_flags=disk_flags,
            head_meta=head_meta,
            cur_cfg_hashes=current_config_hashes,
            prior_prebuilt=prior_prebuilt,
            load_resolved_fn=load_resolved_fn,
            build_graph_fn=build_graph_fn,
        )
        if scoped_graph is not None:
            return scoped_graph, False
    except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        print(f"[blastradius] warning: {exc}; rebuilding snapshot", file=sys.stderr)
        forced_corrupt = True
    return None, forced_corrupt
