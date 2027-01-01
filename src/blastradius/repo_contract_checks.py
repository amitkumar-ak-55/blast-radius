"""Compare baseline and working-tree contracts within the selected repository."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import gc
import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from blastradius.cache import load_pre_edit_snapshot
from blastradius.contract_scope_index import collect_contract_candidate_files
from blastradius.indexer import (
    FileFacts,
    parse_python_source,
    read_source_file,
)
from blastradius.mounted_routes import mounted_server_endpoints
from blastradius.sqlite_cache import LazyFileFactsMap

if TYPE_CHECKING:
    from blastradius.graph import BlastGraph


class _OverlayFactsMap(Mapping[str, FileFacts]):
    """Copy-on-write mapping over a lazy FileFactsMap for baseline overrides."""

    def __init__(self, base: Mapping[str, FileFacts]) -> None:
        self._base = base
        self._overrides: dict[str, FileFacts] = {}
        self._deleted: set[str] = set()

    def set_override(self, key: str, value: FileFacts) -> None:
        self._deleted.discard(key)
        self._overrides[key] = value

    def mark_deleted(self, key: str) -> None:
        self._overrides.pop(key, None)
        self._deleted.add(key)

    def __getitem__(self, key: str) -> FileFacts:
        if key in self._deleted:
            raise KeyError(key)
        if key in self._overrides:
            return self._overrides[key]
        return self._base[key]

    def __iter__(self) -> Any:
        for k in self._base:
            if k not in self._deleted and k not in self._overrides:
                yield k
        for k in self._overrides:
            if k not in self._deleted:
                yield k

    def __len__(self) -> int:
        base_count = sum(
            1 for k in self._base if k not in self._deleted and k not in self._overrides
        )
        return base_count + len(self._overrides)

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str) or key in self._deleted:
            return False
        return key in self._overrides or key in self._base

    def files_with_contracts(self) -> set[str]:
        base_set = (
            self._base.files_with_contracts()
            if isinstance(self._base, LazyFileFactsMap)
            else set(self._base)
        )
        return (base_set - self._deleted) | {
            k for k, v in self._overrides.items() if v.contract_endpoints
        }


def _contract_fact_values(facts_map: Mapping[str, FileFacts]) -> list[FileFacts]:
    if hasattr(facts_map, "files_with_contracts"):
        keys = sorted(facts_map.files_with_contracts())
        if hasattr(facts_map, "prefetch"):
            facts_map.prefetch(keys)
        return [facts_map[p] for p in keys if p in facts_map]
    return list(facts_map.values())


_GIT_PREFIX_CACHE: dict[Path, str] = {}


def _git_show_prefix(repo_root: Path) -> str:
    """Return cached ``git rev-parse --show-prefix`` for ``repo_root``."""
    from blastradius.git_exec import run_git_safe

    resolved = repo_root.resolve()
    cached = _GIT_PREFIX_CACHE.get(resolved)
    if cached is not None:
        return cached
    proc = run_git_safe(
        ["-C", str(resolved), "rev-parse", "--show-prefix"], timeout=10.0, text=False
    )
    prefix = (
        proc.stdout.decode("utf-8", errors="replace").rstrip("\r\n")
        if (proc is not None and proc.returncode == 0)
        else ""
    )
    if len(_GIT_PREFIX_CACHE) > 32:
        _GIT_PREFIX_CACHE.clear()
    _GIT_PREFIX_CACHE[resolved] = prefix
    return prefix


def _load_git_head_sources(repo_root: Path, rel_files: list[str] | set[str]) -> dict[str, str]:
    """Read HEAD versions of ``rel_files`` in one ``git cat-file --batch`` invocation."""
    from blastradius.git_exec import run_git_safe

    ordered = sorted(set(rel_files))
    if not ordered:
        return {}
    prefix = _git_show_prefix(repo_root)
    query = "".join(f"HEAD:{prefix}{rel}\n" for rel in ordered).encode("utf-8")
    proc = run_git_safe(
        ["-C", str(repo_root), "cat-file", "--batch"],
        timeout=15.0,
        text=False,
        input_bytes=query,
    )
    if proc is None or proc.returncode != 0:
        return {}
    out: dict[str, str] = {}
    buf = memoryview(proc.stdout)
    pos = 0
    total = len(buf)
    for rel in ordered:
        nl = proc.stdout.find(b"\n", pos)
        if nl < 0:
            break
        header = bytes(buf[pos:nl]).decode("utf-8", errors="replace")
        pos = nl + 1
        parts = header.rsplit(" ", 2)
        if len(parts) == 3 and parts[1] == "blob":
            size = int(parts[2])
            raw_bytes = bytes(buf[pos : pos + size])
            pos += size + 1  # skip trailing LF
            try:
                out[rel] = raw_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
            except UnicodeDecodeError:
                pass
        elif header.endswith(" missing"):
            continue
        else:
            break
        if pos > total:
            break
    return out


def _load_git_head_source(repo_root: Path, rel_file: str) -> str | None:
    """Read HEAD version of rel_file in memory when no pre-edit snapshot exists."""
    return _load_git_head_sources(repo_root, [rel_file]).get(rel_file)


def _parse_text_facts(rel_file: str, text: str) -> FileFacts | None:
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = norm[:-1].split("\n") if norm.endswith("\n") else (norm.split("\n") if norm else [])
    if rel_file.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".d.ts")):
        from blastradius.ts_parser import parse_ts_source

        return parse_ts_source(rel_file, norm, lines)
    if rel_file.endswith(".py"):
        return parse_python_source(rel_file, norm, lines)
    if rel_file.endswith(".prisma"):
        return FileFacts(file=rel_file, language="prisma", line_count=len(lines))
    return None


def _git_show_path(repo_root: Path, rel_file: str) -> str:
    """Map a selected subdirectory's relative path to the git tree root."""
    return _git_show_prefix(repo_root) + rel_file


def _collect_import_aliases(
    facts_map: Mapping[str, FileFacts],
    res: Any,
    extra_target_files: set[str] | None = None,
    candidate_files: set[str] | None = None,
    ts_configs: list[Any] | None = None,
    precomputed_lookup: tuple[
        dict[str, str],
        dict[str, dict[str, str]],
        tuple[set[str], set[str], set[str]],
    ] | None = None,
) -> dict[str, dict[str, tuple[str, str]]]:
    from blastradius.contract_aliases import collect_import_aliases

    return collect_import_aliases(
        facts_map,
        res,
        extra_target_files,
        candidate_files,
        ts_configs=ts_configs,
        precomputed_lookup=precomputed_lookup,
    )


def _preserve_deleted_producer_aliases(
    current: dict[str, dict[str, tuple[str, str]]],
    baseline: dict[str, dict[str, tuple[str, str]]],
    facts_map: Mapping[str, FileFacts],
    base_facts: Mapping[str, FileFacts] | None = None,
) -> None:
    """Retain unresolved aliases only while their baseline import binding still exists."""
    from blastradius.indexer import module_path_for_file

    for consumer, bindings in baseline.items():
        facts = facts_map.get(consumer)
        if facts is None:
            continue
        local = current.setdefault(consumer, {})
        base_mods_by_loc: dict[str, set[tuple[str, str]]] = {}
        if base_facts is not None and (bfacts := base_facts.get(consumer)) is not None:
            for bimp in bfacts.imports:
                for bname, balias in bimp.names:
                    if bname != "*":
                        base_mods_by_loc.setdefault(balias or bname, set()).add(
                            (bimp.module, bname)
                        )
        curr_mods_by_loc: dict[str, set[tuple[str, str]]] = {}
        for imp in facts.imports:
            for nm, al in imp.names:
                if nm != "*":
                    curr_mods_by_loc.setdefault(al or nm, set()).add((imp.module, nm))
        defined = {d.name.rsplit(".", 1)[-1] for d in facts.definitions}
        unsafe = {assignment.name for assignment in facts.assignments}
        unsafe.update(
            call.raw_name for call in facts.calls if call.locally_shadowed
        )
        if any(name == "*" and not al for imp in facts.imports for name, al in imp.names):
            continue
        for name, target in bindings.items():
            if name in defined or name in unsafe:
                continue
            curr_pairs = curr_mods_by_loc.get(name)
            if not curr_pairs:
                continue
            prod_file, orig = target
            if name in base_mods_by_loc:
                if not (curr_pairs & base_mods_by_loc[name]):
                    continue
            elif (module_path_for_file(prod_file), orig) not in curr_pairs:
                continue
            existing = local.get(name)
            if existing is not None:
                ex_file, ex_orig = existing
                ex_facts = facts_map.get(ex_file)
                ex_defines = ex_facts is not None and (
                    (ex_orig == ex_facts.default_export)
                    or any(
                        d.name == ex_orig or d.name.endswith(f".{ex_orig}")
                        for d in ex_facts.definitions
                    )
                )
                if ex_defines or not ex_file.endswith((".ts", ".tsx", ".js", ".jsx")):
                    continue
                if existing == target:
                    continue
            local[name] = target


def _baseline_needs_ownership(
    base_facts: Mapping[str, Any], targets: set[str]
) -> bool:
    """Return True when pre-edit target facts can change service boundaries."""
    config_names = {
        "pyproject.toml",
        "package.json",
        "Dockerfile",
    }
    config_prefixes = (
        "next.config.",
        "vite.config.",
        "tsconfig.",
        "jsconfig.",
    )
    for rel in targets:
        name = rel.rsplit("/", 1)[-1]
        if name in config_names or name.startswith(config_prefixes):
            return True
        facts = base_facts.get(rel)
        if facts is None:
            continue
        if (
            facts.route_declarations
            or facts.router_inits
            or facts.router_mounts
            or facts.mount_helpers
            or facts.mount_helper_calls
            or facts.next_rewrites
        ):
            return True
        if any(
            ep.protocol == "http" and ep.role == "server"
            for ep in facts.contract_endpoints
        ):
            return True
    return False


def _is_unmaterializable_win_longpath(
    repo_root: Path,
    rel_path: str,
    status_xy: str,
    cached_hashes: Mapping[str, str] | None = None,
) -> bool:
    """Return True for Windows MAX_PATH git checkout misses never present on disk."""
    if os.name != "nt" or status_xy != " D":
        return False
    if cached_hashes is not None and rel_path in cached_hashes:
        return False
    full = repo_root / rel_path
    if len(str(full)) < 258:
        return False
    try:
        return not full.exists()
    except OSError:
        return True


def _collect_git_status_targets(
    git_bin: str,
    repo_root: Path,
    cached_hashes: Mapping[str, str] | None = None,
    *,
    persist_cache: bool = True,
) -> tuple[bool, set[str]]:
    """Return ``(ok, dirty_or_untracked_paths)`` ignoring ``.blastradius/``."""
    from blastradius.git_exec import run_git_safe

    found: set[str] = set()
    loaded_cache = cached_hashes is not None
    lazy_hashes = cached_hashes
    try:
        proc = run_git_safe(
            [
                "-c", "core.quotepath=false",
                "--no-optional-locks", "-C", str(repo_root), "status", "--porcelain", "-z",
                "--", ".",
            ],
            timeout=10.0,
            text=False,
        )
        if proc is None or proc.returncode != 0:
            return False, set()
        prefix = _git_show_prefix(repo_root)
        entries = iter(proc.stdout.decode("utf-8").split("\0"))
        expanded_paths: list[tuple[str, str]] = []
        untracked_dirs: list[str] = []
        for entry in entries:
            if not entry:
                continue
            xy = entry[:2]
            path_str = entry[3:]
            if prefix and path_str.startswith(prefix):
                path_str = path_str[len(prefix):]
            if xy == "??" and path_str.endswith("/"):
                if path_str != ".blastradius/":
                    untracked_dirs.append(path_str)
                continue
            if path_str != ".blastradius" and not path_str.startswith(".blastradius/"):
                expanded_paths.append((xy, path_str))
            if "R" in xy or "C" in xy:
                extra = next(entries)
                if prefix and extra.startswith(prefix):
                    extra = extra[len(prefix):]
                if extra and extra != ".blastradius" and not extra.startswith(".blastradius/"):
                    found.add(extra)
        if untracked_dirs:
            ls_proc = run_git_safe(
                [
                    "-c", "core.quotepath=false",
                    "-C", str(repo_root), "ls-files", "-z", "--others",
                    "--exclude-standard", "--", *untracked_dirs,
                ],
                timeout=10.0,
                text=False,
            )
            if ls_proc is not None and ls_proc.returncode == 0:
                for u_path in ls_proc.stdout.decode("utf-8").split("\0"):
                    if not u_path:
                        continue
                    if prefix and u_path.startswith(prefix):
                        u_path = u_path[len(prefix):]
                    if u_path != ".blastradius" and not u_path.startswith(".blastradius/"):
                        expanded_paths.append(("??", u_path))
        for xy, path_str in expanded_paths:
            skip_long = False
            if _is_unmaterializable_win_longpath(repo_root, path_str, xy, None):
                if not loaded_cache and persist_cache:
                    from blastradius.sqlite_cache import load_sqlite_index

                    sql_idx = load_sqlite_index(repo_root)
                    lazy_hashes = sql_idx[0] if sql_idx is not None else {}
                    loaded_cache = True
                skip_long = _is_unmaterializable_win_longpath(
                    repo_root, path_str, xy, lazy_hashes
                )
            if not skip_long:
                found.add(path_str)
        return True, found
    except (OSError, subprocess.SubprocessError, UnicodeError, StopIteration):
        return False, set()


def _git_commit_exists(git_bin: str, repo_root: Path, rev: str = "HEAD") -> bool:
    """Return True only when ``rev`` resolves to a real commit object in ``repo_root``."""
    from blastradius.git_exec import run_git_safe

    proc = run_git_safe(
        [
            "--no-optional-locks", "-C", str(repo_root),
            "rev-parse", "--verify", f"{rev}^{{commit}}",
        ],
        timeout=10.0,
        text=False,
    )
    return proc is not None and proc.returncode == 0


def run_repo_contract_checks(
    repo_root: Path,
    *,
    persist_cache: bool = True,
    changed_files: set[str] | None = None,
    baseline_sources: dict[str, str] | None = None,
    baseline_dir: Path | None = None,
    on_graph: Callable[[BlastGraph], None] | None = None,
) -> dict[str, Any]:
    """Check contracts, notifying on_graph only when analysis materializes a graph."""
    from blastradius.performance_trace import TRACE
    from blastradius.config_io import read_contained_config_bytes
    from blastradius.contract_checks import (
        ContractFinding,
        check_http_contract_diffs,
        check_jsx_prop_contracts,
        check_python_signature_contracts,
        summarize_contract_findings,
    )
    from blastradius.contract_removal import (
        assess_removed_python_dependencies as _assess_removed_deps,
    )
    from blastradius.http_wrapper_trace import trace_http_wrapper_calls
    from blastradius.indexer import index_repo
    from blastradius.resolver import (
        _load_ts_path_config,
        _resolve_ts_module_file,
        resolve_references,
    )
    from blastradius.service_ownership import build_ownership_index

    from blastradius.snapshot_service import ensure_graph_state
    from blastradius.head_snapshot_cache import load_head_resolved_snapshot
    from blastradius.snapshot_service import _collect_config_hashes, _digest_pairs
    from blastradius.snapshot_service import cached_graph_state

    repo_root = repo_root.resolve()
    targets = set(changed_files or ())
    pre_git_checked = False
    pre_git_discovery_failed = False
    if baseline_dir is None and baseline_sources is None and not targets:
        git_bin = shutil.which("git")
        if git_bin is not None:
            pre_git_checked = True
            status_ok, status_targets = _collect_git_status_targets(
                git_bin, repo_root, persist_cache=persist_cache
            )
            if status_ok:
                targets.update(status_targets)
                head_ok = _git_commit_exists(git_bin, repo_root)
                if not targets and head_ok:
                    return summarize_contract_findings([], unknown_scope_count=0)
                pre_git_discovery_failed = not head_ok
            else:
                pre_git_discovery_failed = True

    gl_state = None
    if (
        persist_cache
        and baseline_dir is None
        and baseline_sources is None
        and not pre_git_discovery_failed
    ):
        from blastradius.incremental_check import prepare_graphless_check_state

        gl_state = prepare_graphless_check_state(
            repo_root,
            targets,
            _load_git_head_source,
            persist_cache=persist_cache,
            status_verified=pre_git_checked and not pre_git_discovery_failed,
        )

    if gl_state is not None:
        curr_facts = gl_state.curr_facts
        curr_res = gl_state.curr_res
        ownership = gl_state.curr_ownership
        base_facts = gl_state.base_facts
        base_res = gl_state.base_res
        base_ownership = gl_state.base_ownership
        base_sources = gl_state.base_sources
        targets = gl_state.targets
        base_root = repo_root
        unknown_scope = len(gl_state.stale)
        unreadable_findings: list[ContractFinding] = []
        discovery_failed = False
    else:
        graph, _, stale = ensure_graph_state(repo_root, persist_cache=persist_cache)
        if on_graph is not None:
            on_graph(graph)
        curr_facts = graph._file_facts
        curr_res = graph.resolution
        ownership = graph._ownership_index

        base_sources = {}
        base_facts = None
        base_root = repo_root
        unknown_scope = len(stale)
        unreadable_findings = []
        discovery_failed = baseline_dir is not None and not baseline_dir.is_dir()
    from contextlib import ExitStack

    with ExitStack() as _ro_stack:
        if hasattr(curr_facts, "scoped_ro"):
            _ro_stack.enter_context(curr_facts.scoped_ro())
        if gl_state is not None and hasattr(gl_state.base_facts, "scoped_ro"):
            _ro_stack.enter_context(gl_state.base_facts.scoped_ro())
        return _run_contract_checks_body(
            repo_root=repo_root,
            persist_cache=persist_cache,
            gl_state=gl_state,
            curr_facts=curr_facts,
            curr_res=curr_res,
            ownership=ownership,
            base_facts=base_facts,
            base_res=base_res if gl_state is not None else None,
            base_ownership=base_ownership if gl_state is not None else None,
            base_sources=base_sources,
            targets=targets,
            base_root=base_root,
            unknown_scope=unknown_scope,
            unreadable_findings=unreadable_findings,
            discovery_failed=discovery_failed,
            pre_git_checked=pre_git_checked,
            pre_git_discovery_failed=pre_git_discovery_failed,
            TRACE=TRACE,
            baseline_sources=baseline_sources,
            baseline_dir=baseline_dir,
            read_contained_config_bytes=read_contained_config_bytes,
            ContractFinding=ContractFinding,
            check_http_contract_diffs=check_http_contract_diffs,
            check_jsx_prop_contracts=check_jsx_prop_contracts,
            check_python_signature_contracts=check_python_signature_contracts,
            assess_removed_deps=_assess_removed_deps,
            trace_http_wrapper_calls=trace_http_wrapper_calls,
            index_repo=index_repo,
            load_ts_path_config=_load_ts_path_config,
            resolve_ts_module_file=_resolve_ts_module_file,
            resolve_references=resolve_references,
            build_ownership_index=build_ownership_index,
            load_head_resolved_snapshot=load_head_resolved_snapshot,
            collect_config_hashes=_collect_config_hashes,
            digest_pairs=_digest_pairs,
            cached_graph_state=cached_graph_state,
        )


def _run_contract_checks_body(**kw: Any) -> dict[str, Any]:
    from blastradius.contract_checks import ContractFinding, summarize_contract_findings
    from blastradius.indexer import ContractEndpoint
    from blastradius.ts_sig_contract_checks import check_ts_function_signature_contracts

    repo_root = kw["repo_root"]
    persist_cache = kw["persist_cache"]
    gl_state = kw["gl_state"]
    curr_facts = kw["curr_facts"]
    curr_res = kw["curr_res"]
    ownership = kw["ownership"]
    base_facts = kw["base_facts"]
    base_res = kw["base_res"]
    base_ownership = kw["base_ownership"]
    base_sources = kw["base_sources"]
    targets = kw["targets"]
    base_root = kw["base_root"]
    unknown_scope = kw["unknown_scope"]
    unreadable_findings = kw["unreadable_findings"]
    discovery_failed = kw["discovery_failed"]
    pre_git_checked = kw["pre_git_checked"]
    pre_git_discovery_failed = kw["pre_git_discovery_failed"]
    TRACE = kw["TRACE"]
    baseline_sources = kw["baseline_sources"]
    baseline_dir = kw["baseline_dir"]
    read_contained_config_bytes = kw["read_contained_config_bytes"]
    check_http_contract_diffs = kw["check_http_contract_diffs"]
    check_jsx_prop_contracts = kw["check_jsx_prop_contracts"]
    check_python_signature_contracts = kw["check_python_signature_contracts"]
    _assess_removed_deps = kw["assess_removed_deps"]
    trace_http_wrapper_calls = kw["trace_http_wrapper_calls"]
    index_repo = kw["index_repo"]
    _load_ts_path_config = kw["load_ts_path_config"]
    _resolve_ts_module_file = kw["resolve_ts_module_file"]
    resolve_references = kw["resolve_references"]
    build_ownership_index = kw["build_ownership_index"]
    load_head_resolved_snapshot = kw["load_head_resolved_snapshot"]
    _collect_config_hashes = kw["collect_config_hashes"]
    _digest_pairs = kw["digest_pairs"]
    cached_graph_state = kw["cached_graph_state"]
    if baseline_dir is not None and baseline_dir.is_dir():
        base_root = baseline_dir
        base_facts = index_repo(baseline_dir)
        for rel in sorted(set(base_facts) | set(curr_facts)):
            cand = baseline_dir / rel
            if not cand.is_file():
                continue
            raw_b, r_err = read_contained_config_bytes(baseline_dir, cand)
            if raw_b is None:
                unreadable_findings.append(
                    ContractFinding(
                        "baseline",
                        "indeterminate",
                        rel,
                        1,
                        f"unreadable_baseline_file: {r_err}",
                        {"file": rel},
                    )
                )
                continue
            try:
                base_sources[rel] = raw_b.decode("utf-8-sig")
            except UnicodeDecodeError:
                unreadable_findings.append(
                    ContractFinding(
                        "baseline",
                        "indeterminate",
                        rel,
                        1,
                        "unreadable_baseline_utf8",
                        {"file": rel},
                    )
                )
    elif baseline_sources is not None:
        base_sources = dict(baseline_sources)
        cand_facts = _OverlayFactsMap(curr_facts)
        for rel, txt in base_sources.items():
            if (parsed := _parse_text_facts(rel, txt)) is not None:
                cand_facts.set_override(rel, parsed)
        base_facts = cand_facts
    elif gl_state is None and baseline_dir is None:
        git_bin = shutil.which("git")
        if pre_git_checked:
            discovery_failed = pre_git_discovery_failed and not targets
        else:
            discovery_failed = not targets and git_bin is None
            if not targets and git_bin is not None:
                status_ok, status_targets = _collect_git_status_targets(
                    git_bin, repo_root, persist_cache=persist_cache
                )
                if status_ok:
                    targets.update(status_targets)
                    if not targets:
                        discovery_failed = not _git_commit_exists(git_bin, repo_root)
                else:
                    discovery_failed = True
        if not discovery_failed and not pre_git_discovery_failed and not targets:
            base_facts = curr_facts
        if targets:
            cand_facts = _OverlayFactsMap(curr_facts)
            found_any = False
            for rel in sorted(targets):
                head_txt = _load_git_head_source(repo_root, rel)
                if head_txt is not None:
                    base_sources[rel] = head_txt
                    if (parsed := _parse_text_facts(rel, head_txt)) is not None:
                        cand_facts.set_override(rel, parsed)
                    found_any = True
                elif (snap := load_pre_edit_snapshot(repo_root, rel)) is not None:
                    cand_facts.set_override(rel, snap["facts"])
                    if isinstance(snap.get("source"), str):
                        base_sources[rel] = snap["source"]
                    found_any = True
                elif _git_commit_exists(git_bin, repo_root) if git_bin is not None else False:
                    cand_facts.mark_deleted(rel)
                    found_any = True
            if found_any:
                base_facts = cand_facts
        if pre_git_discovery_failed and base_facts is None:
            discovery_failed = True

    from blastradius.contract_outgoing import check_python_outgoing_contracts
    from blastradius.contract_outgoing_extra import collect_client_endpoints

    ts_configs = _load_ts_path_config(
        repo_root,
        known_files=(
            (set(curr_facts) | set(gl_state.known_config_files))
            if gl_state is not None and gl_state.known_config_files
            else None
        ),
    )
    with TRACE.stage("filefacts_hydration_and_http_surface"):
        curr_server_eps = mounted_server_endpoints(
            _contract_fact_values(curr_facts), curr_res.resolved_routes
        )
    if gl_state is None:
        gc.collect()
    if getattr(curr_res, "has_traced_http_calls", False):
        traced_calls = list(curr_res.traced_http_calls)
    else:
        curr_facts_dict = curr_facts if isinstance(curr_facts, dict) else dict(curr_facts)
        with TRACE.stage("http_contract_discovery"):
            traced_calls = trace_http_wrapper_calls(
                curr_facts,
                lambda sf, mod: _resolve_ts_module_file(sf, mod, curr_facts_dict, ts_configs),
                repo_root=repo_root,
            )
    curr_client_eps = collect_client_endpoints(curr_facts, curr_res, traced_calls)

    base_ownership_init: Any = None
    base_res_init: Any = None
    base_ownership = base_ownership_init
    base_res = base_res_init
    base_server_eps: tuple[ContractEndpoint, ...] | None = None
    if gl_state is not None:
        base_ownership_val = gl_state.base_ownership
        base_res_val = gl_state.base_res
        base_ownership = base_ownership_val
        base_res = base_res_val
        same_contract_set = (
            base_res_val is curr_res
            and hasattr(curr_facts, "files_with_contracts")
            and hasattr(gl_state.base_facts, "files_with_contracts")
            and not (
                targets
                & (curr_facts.files_with_contracts() | gl_state.base_facts.files_with_contracts())
            )
        )
        if same_contract_set:
            base_server_eps = curr_server_eps
        else:
            with TRACE.stage("baseline_filefacts_hydration_and_http_surface"):
                base_server_eps = mounted_server_endpoints(
                    _contract_fact_values(gl_state.base_facts), base_res_val.resolved_routes
                )
    scoped_baseline = (
        set(targets)
        if targets and baseline_dir is None and baseline_sources is None
        else None
    )
    if gl_state is None and base_facts is curr_facts:
        base_res = curr_res
        base_ownership = ownership
        base_server_eps = curr_server_eps
    elif gl_state is None and base_facts is not None:
        cached = cached_graph_state(repo_root) if persist_cache else None
        baseline_loaded = None
        baseline_loaded_from_head = False
        config_digest = _digest_pairs(_collect_config_hashes(repo_root).items())
        if persist_cache and scoped_baseline is not None and cached is not None:
            baseline_loaded = load_head_resolved_snapshot(
                repo_root, cached[2], scoped_baseline, config_digest,
            )
            baseline_loaded_from_head = baseline_loaded is not None
        if persist_cache and scoped_baseline is not None and baseline_loaded is None:
            from blastradius.cache import load_resolved_snapshot
            from blastradius.sqlite_cache import load_sqlite_head_meta

            head_meta = load_sqlite_head_meta(repo_root)
            if head_meta is not None and head_meta.get("config_digest") == config_digest:
                head_facts_digest = head_meta.get("facts_digest")
                if isinstance(head_facts_digest, str):
                    loaded = load_resolved_snapshot(
                        repo_root, head_facts_digest, config_digest, baseline=True,
                    )
                    if isinstance(loaded, tuple) and len(loaded) == 2:
                        baseline_loaded = loaded
                        baseline_loaded_from_head = True
        if baseline_loaded is not None:
            base_res, base_ownership = baseline_loaded
        else:
            ts_changed = any(
                rel.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"))
                or rel.rsplit("/", 1)[-1].startswith(("next.config.", "vite.config."))
                for rel in (scoped_baseline or ())
            )
            base_facts_dict = (
                base_facts if isinstance(base_facts, dict) else dict(base_facts)
            )
            base_src_ovr = (
                {k: v.encode("utf-8") for k, v in base_sources.items()} if base_sources else None
            )
            base_res = resolve_references(
                base_facts_dict,
                repo_root=base_root,
                restrict_call_sources=scoped_baseline,
                reuse_nextjs=curr_res if scoped_baseline is not None and not ts_changed else None,
                source_overrides=base_src_ovr,
            )
        if baseline_loaded_from_head:
            # The persisted HEAD baseline already carries the ownership index
            # corresponding to its exact source/configuration identity.
            pass
        elif scoped_baseline is not None and not _baseline_needs_ownership(
            base_facts, scoped_baseline
        ):
            # Ordinary source edits leave every service boundary unchanged, so the
            # current ownership index is also the pre-edit index.
            base_ownership = ownership
        else:
            base_ownership = build_ownership_index(base_facts, base_root)
        base_server_eps = mounted_server_endpoints(
            _contract_fact_values(base_facts), base_res.resolved_routes
        )
        gc.collect()

    base_client_eps: tuple[ContractEndpoint, ...] | None = None
    if base_facts is not None and base_res is not None:
        if base_facts is curr_facts and base_res is curr_res:
            base_client_eps = tuple(curr_client_eps)
        elif (
            gl_state is not None
            and base_res is curr_res
            and hasattr(curr_facts, "files_with_contracts")
            and hasattr(base_facts, "files_with_contracts")
            and not (
                targets & (curr_facts.files_with_contracts() | base_facts.files_with_contracts())
            )
        ):
            base_client_eps = tuple(curr_client_eps)
        else:
            if getattr(base_res, "has_traced_http_calls", False):
                base_traced = list(base_res.traced_http_calls)
            else:
                base_facts_dict_tr = (
                    base_facts if isinstance(base_facts, dict) else dict(base_facts)
                )
                base_ts_cfgs = (
                    ts_configs if base_root == repo_root else _load_ts_path_config(base_root)
                )
                base_traced = trace_http_wrapper_calls(
                    base_facts,
                    lambda sf, mod: _resolve_ts_module_file(
                        sf, mod, base_facts_dict_tr, base_ts_cfgs
                    ),
                    repo_root=base_root,
                    source_overrides=(
                        {k: v.encode("utf-8") for k, v in base_sources.items()}
                        if base_sources
                        else None
                    ),
                )
            base_client_eps = tuple(collect_client_endpoints(base_facts, base_res, base_traced))

    findings: list[ContractFinding] = list(unreadable_findings)
    if discovery_failed:
        findings.append(ContractFinding(
            "baseline", "indeterminate", ".", 1, "no_baseline_available", {}
        ))
    with TRACE.stage("contract_comparison"):
        findings.extend(
            check_http_contract_diffs(
                base_server_eps,
                curr_server_eps,
                tuple(curr_client_eps),
                ownership,
                traced_calls,
                baseline_ownership_index=base_ownership,
                rewrite_evidence=getattr(curr_res, "client_rewrite_evidence", None),
                baseline_client_endpoints=base_client_eps,
                changed_files=targets,
            )
        )

    if base_facts is None and targets:
        for rel in sorted(targets):
            if rel.endswith((".py", ".tsx", ".jsx")):
                findings.append(
                    ContractFinding(
                        "baseline", "indeterminate", rel, 1, "no_baseline_available", {"file": rel}
                    )
                )

    from blastradius.contract_module_aliases import (
        collect_py_module_aliases,
        collect_ts_namespace_aliases,
    )
    from blastradius.tsx_barrel_helpers import resolve_ts_namespace_components

    py_consumers: dict[str, str] = {}
    unchanged_py_producers: dict[str, str] = {}
    ts_consumers: dict[str, str] = {}
    ts_all_sources: dict[str, str] = {}
    aliases_by_file: dict[str, dict[str, tuple[str, str]]] = {}
    base_aliases_by_file: dict[str, dict[str, tuple[str, str]]] = {}
    py_mod_aliases: dict[str, dict[str, str]] = {}
    base_py_mod_aliases: dict[str, dict[str, str]] = {}
    ts_ns_aliases: dict[str, dict[str, str]] = {}
    ts_ns_components: dict[str, dict[str, tuple[str, str]]] = {}
    extra_jsx_producers: set[str] = set()
    needed_unchanged_jsx_prods: set[str] = set()
    extra_ts_fn_producers: set[str] = set()
    needed_unchanged_ts_fn_prods: set[str] = set()
    changed_ts_fn: set[str] = set()
    all_ts_fn_producers: set[str] = set()
    _ts_fn_exts = (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs")
    changed_py: set[str] = set()
    changed_jsx: set[str] = set()
    if base_sources or (targets & set(curr_facts)):
        curr_file_keys = set(curr_facts)
        deleted_files = set(base_sources) - curr_file_keys
        with TRACE.stage("dependency_expansion"):
            candidate_files = collect_contract_candidate_files(
                targets, base_sources, curr_res, base_res, curr_file_keys, curr_facts=curr_facts
            )
        if hasattr(curr_facts, "prefetch"):
            curr_facts.prefetch(sorted(candidate_files & curr_file_keys))
        if (
            base_facts is not None
            and base_facts is not curr_facts
            and hasattr(base_facts, "prefetch")
        ):
            if (
                not deleted_files
                and base_res is not None
                and (
                    base_res is curr_res
                    or (
                        curr_res.core_edge_end == base_res.core_edge_end
                        and curr_res.reexport_aliases == base_res.reexport_aliases
                    )
                )
            ):
                base_facts.prefetch(sorted(targets & set(base_facts)))
            else:
                base_facts.prefetch(sorted(candidate_files & set(base_facts)))
        from blastradius.contract_module_aliases import (
            build_py_module_lookup,
            build_scoped_mod_to_file,
        )

        shared_all_files = deleted_files | curr_file_keys
        shared_mod_to_file, shared_scoped_maps = build_scoped_mod_to_file(shared_all_files)
        shared_py_lookup = build_py_module_lookup(shared_mod_to_file, shared_scoped_maps)
        shared_lookup_tuple = (shared_mod_to_file, shared_scoped_maps, shared_py_lookup)
        aliases_by_file = _collect_import_aliases(
            curr_facts,
            curr_res,
            deleted_files,
            candidate_files=candidate_files,
            ts_configs=ts_configs,
            precomputed_lookup=shared_lookup_tuple,
        )
        py_mod_aliases = collect_py_module_aliases(
            curr_facts, deleted_files, candidate_files=candidate_files
        )
        has_ts_edit = any(
            f.endswith((".ts", ".tsx", ".jsx", ".d.ts"))
            for f in (set(base_sources) | targets)
        )
        ts_ns_aliases = (
            collect_ts_namespace_aliases(
                curr_facts, ts_configs, candidate_files=candidate_files
            )
            if has_ts_edit
            else {}
        )
        ts_ns_components = (
            resolve_ts_namespace_components(
                curr_facts, ts_configs, candidate_files=candidate_files
            )
            if has_ts_edit
            else {}
        )
        if base_facts is not None and base_res is not None:
            if (
                not deleted_files
                and (
                    base_res is curr_res
                    or (
                        curr_res.core_edge_end == base_res.core_edge_end
                        and curr_res.reexport_aliases == base_res.reexport_aliases
                    )
                )
            ):
                imp_changed = {
                    t
                    for t in targets
                    if t not in curr_facts
                    or t not in base_facts
                    or base_facts[t].imports != curr_facts[t].imports
                    or base_facts[t].reexports != curr_facts[t].reexports
                }
                base_chg_al = (
                    _collect_import_aliases(
                        base_facts,
                        base_res,
                        candidate_files=imp_changed,
                        ts_configs=ts_configs,
                        precomputed_lookup=shared_lookup_tuple if not deleted_files else None,
                    )
                    if imp_changed
                    else {}
                )
                base_aliases_by_file = {**aliases_by_file, **base_chg_al}
                base_chg_mod = collect_py_module_aliases(
                    base_facts, candidate_files=targets
                )
                base_py_mod_aliases = {**py_mod_aliases, **base_chg_mod}
            else:
                base_aliases_by_file = _collect_import_aliases(
                    base_facts,
                    base_res,
                    candidate_files=candidate_files,
                    ts_configs=ts_configs,
                )
                base_py_mod_aliases = collect_py_module_aliases(
                    base_facts, candidate_files=candidate_files
                )
            _preserve_deleted_producer_aliases(
                aliases_by_file,
                base_aliases_by_file,
                curr_facts,
                base_facts=base_facts,
            )

        base_ts_targets = {f for f in base_sources if f.endswith((".ts", ".tsx", ".d.ts"))}
        changed_py = {r for r in (set(base_sources) | targets) if r.endswith(".py")}
        changed_jsx = {r for r in (set(base_sources) | targets) if r.endswith((".tsx", ".jsx"))}
        changed_ts_fn = {
            r
            for r in (set(base_sources) | targets)
            if r.endswith(_ts_fn_exts) and not r.endswith(".d.ts")
        }
        from blastradius.contract_fingerprints import ts_graph_surface_unchanged

        def _has_ts_type_or_surface_change(rel_path: str) -> bool:
            if (
                rel_path not in curr_facts
                or base_facts is None
                or rel_path not in base_facts
                or not ts_graph_surface_unchanged(curr_facts[rel_path], base_facts[rel_path])
            ):
                return True
            old_t = base_sources.get(rel_path)
            if old_t is None:
                return False
            try:
                new_t = (repo_root / rel_path).read_text(encoding="utf-8-sig")
            except OSError:
                return True
            import re

            type_pat = re.compile(r"^\s*(?:export\s+)?(?:interface|type)\s+", re.M)
            return old_t != new_t and bool(type_pat.search(old_t) or type_pat.search(new_t))

        surface_changed_ts = (
            {f for f in base_ts_targets if _has_ts_type_or_surface_change(f)}
            if base_ts_targets
            else set()
        )
        if surface_changed_ts:
            reach_ts = set(surface_changed_ts)
            for _ in range(5):
                added_ts: set[str] = set()
                for prod in sorted(candidate_files & curr_file_keys):
                    if (
                        not prod.endswith(_ts_fn_exts)
                        or prod.endswith(".d.ts")
                        or prod in reach_ts
                    ):
                        continue
                    cfacts = curr_facts[prod]
                    if any(
                        (
                            tgt := _resolve_ts_module_file(
                                prod, imp.module, curr_facts, ts_configs
                            )
                        )
                        is not None
                        and tgt in reach_ts
                        for imp in cfacts.reexports
                    ):
                        added_ts.add(prod)
                        if prod not in changed_ts_fn:
                            extra_ts_fn_producers.add(prod)
                        if prod.endswith((".tsx", ".jsx")) and prod not in changed_jsx:
                            extra_jsx_producers.add(prod)
                    elif (
                        prod.endswith((".tsx", ".jsx"))
                        and prod not in changed_jsx
                        and any(
                            (
                                tgt := _resolve_ts_module_file(
                                    prod, imp.module, curr_facts, ts_configs
                                )
                            )
                            is not None
                            and tgt in reach_ts
                            for imp in cfacts.imports
                        )
                    ):
                        added_ts.add(prod)
                        extra_jsx_producers.add(prod)
                if not added_ts:
                    break
                reach_ts.update(added_ts)
        all_jsx_producers = changed_jsx | extra_jsx_producers
        all_ts_fn_producers = changed_ts_fn | extra_ts_fn_producers

        needed_py: set[str] = set(changed_py)
        needed_unchanged_py_prods: set[str] = set()
        needed_ts_consumers: set[str] = set(all_jsx_producers) | set(all_ts_fn_producers)
        for cfile, mp in aliases_by_file.items():
            if cfile not in curr_facts:
                continue
            if cfile.endswith(".py") and any(tgt in changed_py for _, (tgt, _) in mp.items()):
                needed_py.add(cfile)
            elif cfile.endswith((".tsx", ".jsx")) and any(
                tgt in all_jsx_producers for _, (tgt, _) in mp.items()
            ):
                needed_ts_consumers.add(cfile)
            if (
                cfile.endswith(_ts_fn_exts)
                and not cfile.endswith(".d.ts")
                and any(tgt in all_ts_fn_producers for _, (tgt, _) in mp.items())
            ):
                needed_ts_consumers.add(cfile)
        for cfile, mmp in py_mod_aliases.items():
            if cfile in curr_facts and cfile.endswith(".py") and any(
                tgt in changed_py for tgt in mmp.values()
            ):
                needed_py.add(cfile)
        for cfile, nsmp in ts_ns_aliases.items():
            if cfile in curr_facts and cfile.endswith(_ts_fn_exts) and not cfile.endswith(".d.ts"):
                if any(tgt in all_jsx_producers for tgt in nsmp.values()) and cfile.endswith(
                    (".tsx", ".jsx")
                ):
                    needed_ts_consumers.add(cfile)
                if any(tgt in all_ts_fn_producers for tgt in nsmp.values()):
                    needed_ts_consumers.add(cfile)
        for cfile, nscmp in ts_ns_components.items():
            if cfile in curr_facts and cfile.endswith((".tsx", ".jsx")) and any(
                tgt in all_jsx_producers for tgt, _ in nscmp.values()
            ):
                needed_ts_consumers.add(cfile)
        for cfile in changed_ts_fn & curr_file_keys:
            for mp_src in (aliases_by_file.get(cfile, {}), base_aliases_by_file.get(cfile, {})):
                for _, (tgt, _) in mp_src.items():
                    if (
                        tgt.endswith(_ts_fn_exts)
                        and not tgt.endswith(".d.ts")
                        and tgt not in all_ts_fn_producers
                        and tgt in curr_facts
                    ):
                        needed_unchanged_ts_fn_prods.add(tgt)
            for tgt in ts_ns_aliases.get(cfile, {}).values():
                if (
                    tgt.endswith(_ts_fn_exts)
                    and not tgt.endswith(".d.ts")
                    and tgt not in all_ts_fn_producers
                    and tgt in curr_facts
                ):
                    needed_unchanged_ts_fn_prods.add(tgt)
        for cfile in changed_py & curr_file_keys:
            for mp_src in (aliases_by_file.get(cfile, {}), base_aliases_by_file.get(cfile, {})):
                for _, (tgt, _) in mp_src.items():
                    if tgt.endswith(".py") and tgt not in changed_py and tgt in curr_facts:
                        needed_unchanged_py_prods.add(tgt)
            for m_src in (py_mod_aliases.get(cfile, {}), base_py_mod_aliases.get(cfile, {})):
                for tgt in m_src.values():
                    if tgt.endswith(".py") and tgt not in changed_py and tgt in curr_facts:
                        needed_unchanged_py_prods.add(tgt)
        for cfile in changed_jsx & curr_file_keys:
            for mp_src in (aliases_by_file.get(cfile, {}), base_aliases_by_file.get(cfile, {})):
                for _, (tgt, _) in mp_src.items():
                    if (
                        tgt.endswith((".tsx", ".jsx"))
                        and tgt not in all_jsx_producers
                        and tgt in curr_facts
                    ):
                        needed_unchanged_jsx_prods.add(tgt)
            for tgt in ts_ns_aliases.get(cfile, {}).values():
                if (
                    tgt.endswith((".tsx", ".jsx"))
                    and tgt not in all_jsx_producers
                    and tgt in curr_facts
                ):
                    needed_unchanged_jsx_prods.add(tgt)
            for tgt, _ in ts_ns_components.get(cfile, {}).values():
                if (
                    tgt.endswith((".tsx", ".jsx"))
                    and tgt not in all_jsx_producers
                    and tgt in curr_facts
                ):
                    needed_unchanged_jsx_prods.add(tgt)

        has_jsx_check = bool(
            all_jsx_producers
            or needed_unchanged_jsx_prods
            or any(r.endswith((".tsx", ".jsx")) for r in (set(base_sources) | targets))
        )
        needed_ts_types: set[str] = (
            (
                set(all_jsx_producers)
                | needed_unchanged_jsx_prods
                | {f for f in base_ts_targets if f in curr_facts}
            )
            if has_jsx_check
            else set()
        )
        frontier = list(needed_ts_types)
        for _ in range(5):
            if not frontier:
                break
            if hasattr(curr_facts, "prefetch"):
                curr_facts.prefetch(frontier)
            if (
                base_facts is not None
                and base_facts is not curr_facts
                and hasattr(base_facts, "prefetch")
            ):
                base_facts.prefetch(frontier)
            nxt: list[str] = []
            for tf in frontier:
                for facts_map in (curr_facts, base_facts):
                    if facts_map is None:
                        continue
                    tfacts = facts_map.get(tf)
                    if tfacts is None:
                        continue
                    for imp in (*tfacts.imports, *tfacts.reexports):
                        tgt = _resolve_ts_module_file(tf, imp.module, curr_facts, ts_configs)
                        if tgt is not None and tgt in curr_facts and tgt not in needed_ts_types:
                            needed_ts_types.add(tgt)
                            nxt.append(tgt)
            frontier = nxt

        for rel in sorted(
            needed_py
            | needed_unchanged_py_prods
            | needed_ts_consumers
            | needed_ts_types
            | needed_unchanged_jsx_prods
            | needed_unchanged_ts_fn_prods
        ):
            # Only read files that the current index validated. A tracked file
            # replaced by an escaping symlink disappears from curr_facts; reading
            # it here would leak external bytes. read_source_file re-resolves and
            # enforces containment against repo_root as a TOCTOU backstop.
            if rel not in curr_facts:
                continue
            _posix, source_text, _lines, _warnings = read_source_file(
                repo_root / rel, repo_root
            )
            if source_text is None:
                unknown_scope += 1
                continue
            if rel in needed_py:
                py_consumers[rel] = source_text
            if rel in needed_unchanged_py_prods:
                unchanged_py_producers[rel] = source_text
            if (
                rel in needed_ts_types
                or rel in needed_ts_consumers
                or rel in needed_unchanged_jsx_prods
            ):
                ts_all_sources[rel] = source_text
            if (
                rel in needed_ts_consumers
                or rel in needed_unchanged_jsx_prods
                or rel in needed_unchanged_ts_fn_prods
            ):
                ts_consumers[rel] = source_text

    old_type_sources = {**ts_all_sources, **base_sources}
    out_surface_cache: dict[str, tuple[str, Any]] = {}
    checked_jsx: set[str] = set()
    checked_ts_fn: set[str] = set()
    all_check_rels = sorted(set(base_sources) | (targets & set(curr_facts)))
    for rel in all_check_rels:
        old_txt = base_sources.get(rel, "")
        if rel.endswith(".py"):
            new_txt = py_consumers.get(rel, "")
            if rel not in curr_facts or rel in py_consumers:
                findings.extend(
                    check_python_signature_contracts(
                        rel,
                        old_txt,
                        new_txt,
                        py_consumers,
                        aliases_by_file,
                        old_consumer_sources=base_sources,
                        old_imported_module_aliases=base_aliases_by_file,
                        module_aliases=py_mod_aliases,
                        old_module_aliases=base_py_mod_aliases,
                        producer_exists=(rel in curr_facts),
                    )
                )
            if rel in changed_py and rel in py_consumers:
                base_rem_py = any(
                    pf.endswith(".py") and loc not in aliases_by_file.get(rel, {})
                    for loc, (pf, _) in base_aliases_by_file.get(rel, {}).items()
                )
                findings.extend(
                    check_python_outgoing_contracts(
                        rel,
                        old_txt,
                        py_consumers[rel],
                        unchanged_py_producers,
                        base_aliases_by_file,
                        aliases_by_file,
                        old_module_aliases=base_py_mod_aliases,
                        new_module_aliases=py_mod_aliases,
                        same_file_check=True,
                        suppress_same_file_compat=base_rem_py,
                        producer_surface_cache=out_surface_cache,
                    )
                )
        elif rel.endswith(_ts_fn_exts) and not rel.endswith(".d.ts"):
            new_txt = ts_consumers.get(rel, "")
            if rel.endswith((".tsx", ".jsx")) and rel in base_sources:
                if rel not in curr_facts or rel in ts_consumers:
                    checked_jsx.add(rel)
                    findings.extend(
                        check_jsx_prop_contracts(
                            rel,
                            old_txt,
                            new_txt,
                            ts_consumers,
                            aliases_by_file,
                            old_type_sources=old_type_sources,
                            new_type_sources=ts_all_sources,
                            old_consumer_sources=base_sources,
                            module_namespaces=ts_ns_aliases,
                            module_namespace_components=ts_ns_components,
                            ts_configs=ts_configs,
                        )
                    )
            if rel not in curr_facts or rel in ts_consumers:
                checked_ts_fn.add(rel)
                findings.extend(
                    check_ts_function_signature_contracts(
                        rel,
                        old_txt,
                        new_txt,
                        ts_consumers,
                        aliases_by_file,
                        old_consumer_sources=base_sources,
                        old_imported_module_aliases=base_aliases_by_file,
                        module_namespaces=ts_ns_aliases,
                        producer_exists=(rel in curr_facts),
                    )
                )

    for prod in sorted(extra_ts_fn_producers):
        if prod in checked_ts_fn or prod not in ts_consumers:
            continue
        checked_ts_fn.add(prod)
        findings.extend(
            check_ts_function_signature_contracts(
                prod,
                ts_consumers[prod],
                ts_consumers[prod],
                ts_consumers,
                aliases_by_file,
                old_consumer_sources=base_sources,
                old_imported_module_aliases=base_aliases_by_file,
                module_namespaces=ts_ns_aliases,
                producer_exists=True,
            )
        )

    changed_ts_consumer_map = {
        k: ts_consumers[k] for k in sorted(changed_ts_fn) if k in ts_consumers
    }
    for uprod in sorted(needed_unchanged_ts_fn_prods):
        if uprod in checked_ts_fn or uprod not in ts_consumers or not changed_ts_consumer_map:
            continue
        findings.extend(
            check_ts_function_signature_contracts(
                uprod,
                ts_consumers[uprod],
                ts_consumers[uprod],
                changed_ts_consumer_map,
                aliases_by_file,
                old_consumer_sources=base_sources,
                old_imported_module_aliases=base_aliases_by_file,
                module_namespaces=ts_ns_aliases,
                producer_exists=True,
            )
        )

    for prod in sorted(extra_jsx_producers):
        if prod in checked_jsx or prod not in ts_consumers:
            continue
        checked_jsx.add(prod)
        findings.extend(
            check_jsx_prop_contracts(
                prod,
                ts_consumers[prod],
                ts_consumers[prod],
                ts_consumers,
                aliases_by_file,
                old_type_sources=old_type_sources,
                new_type_sources=ts_all_sources,
                old_consumer_sources=base_sources,
                module_namespaces=ts_ns_aliases,
                module_namespace_components=ts_ns_components,
                ts_configs=ts_configs,
            )
        )

    for uprod in sorted(needed_unchanged_jsx_prods):
        if uprod in checked_jsx or uprod not in ts_consumers:
            continue
        findings.extend(
            check_jsx_prop_contracts(
                uprod,
                ts_consumers[uprod],
                ts_consumers[uprod],
                ts_consumers,
                aliases_by_file,
                old_type_sources=old_type_sources,
                new_type_sources=ts_all_sources,
                old_consumer_sources=base_sources,
                module_namespaces=ts_ns_aliases,
                module_namespace_components=ts_ns_components,
                ts_configs=ts_configs,
                consumer_filter=changed_jsx,
            )
        )

    rem_findings, assessed_removed_scope = (
        ([], 0)
        if not py_consumers
        else _assess_removed_deps(
            py_consumers, base_sources, base_facts, curr_facts,
            base_aliases_by_file, aliases_by_file,
            all_py_sources={**unchanged_py_producers, **py_consumers},
        )
    )
    findings.extend(rem_findings)

    if gl_state is not None and hasattr(gl_state.base_facts, "close"):
        gl_state.base_facts.close()
    return summarize_contract_findings(
        findings,
        unknown_scope_count=unknown_scope,
        assessed_scope_count=assessed_removed_scope,
    )
