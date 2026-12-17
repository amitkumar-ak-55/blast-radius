"""Compare baseline and working-tree contracts within the selected repository."""

from __future__ import annotations

from collections.abc import Mapping
import shutil
import subprocess
from pathlib import Path
from typing import Any

from blastradius.cache import load_pre_edit_snapshot
from blastradius.contract_scope_index import collect_contract_candidate_files
from blastradius.indexer import (
    FileFacts,
    language_for_file,
    parse_python_source,
    read_source_file,
)
from blastradius.mounted_routes import mounted_server_endpoints
from blastradius.sqlite_cache import LazyFileFactsMap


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
        return [facts_map[p] for p in sorted(facts_map.files_with_contracts()) if p in facts_map]
    return list(facts_map.values())


def _load_git_head_source(repo_root: Path, rel_file: str) -> str | None:
    """Read HEAD version of rel_file in memory when no pre-edit snapshot exists."""
    git_bin = shutil.which("git")
    if git_bin is None:
        return None
    try:
        proc = subprocess.run(
            [git_bin, "-C", str(repo_root), "show", f"HEAD:{_git_show_path(repo_root, rel_file)}"],
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        return proc.stdout.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        return None


def _parse_text_facts(rel_file: str, text: str) -> FileFacts:
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = norm[:-1].split("\n") if norm.endswith("\n") else (norm.split("\n") if norm else [])
    if language_for_file(rel_file) == "typescript":
        from blastradius.ts_parser import parse_ts_source

        return parse_ts_source(rel_file, norm, lines)
    return parse_python_source(rel_file, norm, lines)


def _git_show_path(repo_root: Path, rel_file: str) -> str:
    """Map a selected subdirectory's relative path to the git tree root."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--show-prefix"],
        capture_output=True, check=False, timeout=10,
    )
    prefix = (
        proc.stdout.decode("utf-8", errors="replace").rstrip("\r\n")
        if proc.returncode == 0 else ""
    )
    return prefix + rel_file


def _collect_import_aliases(
    facts_map: Mapping[str, FileFacts],
    res: Any,
    extra_target_files: set[str] | None = None,
    candidate_files: set[str] | None = None,
) -> dict[str, dict[str, tuple[str, str]]]:
    from blastradius.indexer import module_path_for_file

    aliases: dict[str, dict[str, tuple[str, str]]] = {}
    import_targets: dict[tuple[str, str], tuple[int, str]] = {}
    candidate_orders: dict[tuple[str, str], int] = {}
    groups: dict[str, dict[str, list[str]]] = {}
    for group, targets in getattr(res, "candidate_targets", {}).items():
        suffixes: dict[str, list[str]] = {}
        for name, file in targets:
            parts = name.split(".")
            for offset in range(1, len(parts)):
                suffix = ".".join(parts[offset:])
                prior = suffixes.setdefault(suffix, [])
                if file in prior:
                    prior.remove(file)
                prior.append(file)
                del prior[:-2]
        groups[group] = suffixes
    for order, edge in enumerate(res.edges):
        if candidate_files is not None and edge.source_file not in candidate_files:
            continue
        if edge.candidate_group:
            candidate_orders[edge.source_file, edge.candidate_group] = order
            suffixes = groups[edge.candidate_group]
            orig = edge.candidate_group.split(":", 1)[1]
            targets = suffixes.get(orig, [])
            for target in reversed(targets):
                if target != edge.source_file:
                    aliases.setdefault(edge.source_file, {})[orig] = (target, orig)
                    break
            continue
        if edge.target_file and "." in edge.target_name:
            parts = edge.target_name.split(".")
            for offset in range(1, len(parts)):
                import_targets[edge.source_file, ".".join(parts[offset:])] = (
                    order, edge.target_file
                )
        if edge.target_file and edge.source_file != edge.target_file:
            orig = edge.target_name.rsplit(".", 1)[-1]
            if orig:
                aliases.setdefault(edge.source_file, {})[orig] = (edge.target_file, orig)
    fact_keys = set(facts_map)
    all_files = (extra_target_files or set()) | fact_keys
    mod_to_file = {module_path_for_file(f): f for f in all_files}
    scan_files = (
        sorted(candidate_files & fact_keys) if candidate_files is not None else fact_keys
    )
    for cfile in scan_files:
        cfacts = facts_map[cfile]
        for imp in cfacts.imports:
            tgt_by_mod = mod_to_file.get(imp.module)
            for orig, alias in imp.names:
                loc = alias or orig
                if tgt_by_mod is not None:
                    aliases.setdefault(cfile, {})[loc] = (tgt_by_mod, orig)
                    continue
                match = import_targets.get((cfile, orig), (-1, ""))
                family = "python" if cfacts.language == "python" else "typescript"
                group = f"{family}:{orig.rsplit('.', 1)[-1]}"
                candidate_order = candidate_orders.get((cfile, group), -1)
                targets = groups.get(group, {}).get(orig, [])
                if targets and candidate_order > match[0]:
                    match = (candidate_order, targets[-1])
                if match[1]:
                    aliases.setdefault(cfile, {})[loc] = (match[1], orig)
    return aliases


def _preserve_deleted_producer_aliases(
    current: dict[str, dict[str, tuple[str, str]]],
    baseline: dict[str, dict[str, tuple[str, str]]],
    facts_map: Mapping[str, FileFacts],
) -> None:
    """Retain unresolved aliases only while their explicit import still exists."""
    for consumer, bindings in baseline.items():
        facts = facts_map.get(consumer)
        if facts is None:
            continue
        local = current.setdefault(consumer, {})
        explicit = {
            alias or name
            for imp in facts.imports
            for name, alias in imp.names
            if name != "*"
        }
        defined = {d.name.rsplit(".", 1)[-1] for d in facts.definitions}
        unsafe = {assignment.name for assignment in facts.assignments}
        unsafe.update(
            call.raw_name for call in facts.calls if call.locally_shadowed
        )
        if any(name == "*" for imp in facts.imports for name, _ in imp.names):
            continue
        for name, target in bindings.items():
            if name in local or name not in explicit or name in defined or name in unsafe:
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


def _collect_git_status_targets(git_bin: str, repo_root: Path) -> tuple[bool, set[str]]:
    """Return ``(ok, dirty_or_untracked_paths)`` ignoring ``.blastradius/``."""
    found: set[str] = set()
    try:
        proc = subprocess.run(
            [git_bin, "-c", "core.quotepath=false", "--no-optional-locks", "-C", str(repo_root),
             "status", "--porcelain", "-z", "--untracked-files=all", "--", "."],
            capture_output=True,
            check=False,
            timeout=10,
        )
        if proc.returncode != 0:
            return False, set()
        prefix = _git_show_path(repo_root, "")
        entries = iter(proc.stdout.decode("utf-8").split("\0"))
        for entry in entries:
            if not entry:
                continue
            path_str = entry[3:]
            if prefix and path_str.startswith(prefix):
                path_str = path_str[len(prefix):]
            if path_str != ".blastradius" and not path_str.startswith(".blastradius/"):
                found.add(path_str)
            if "R" in entry[:2] or "C" in entry[:2]:
                extra = next(entries)
                if prefix and extra.startswith(prefix):
                    extra = extra[len(prefix):]
                if extra and extra != ".blastradius" and not extra.startswith(".blastradius/"):
                    found.add(extra)
        return True, found
    except (OSError, subprocess.SubprocessError, UnicodeError, StopIteration):
        return False, set()


def _git_commit_exists(git_bin: str, repo_root: Path, rev: str = "HEAD") -> bool:
    """Return True only when ``rev`` resolves to a real commit object in ``repo_root``."""
    try:
        proc = subprocess.run(
            [git_bin, "--no-optional-locks", "-C", str(repo_root),
             "rev-parse", "--verify", f"{rev}^{{commit}}"],
            capture_output=True,
            check=False,
            timeout=10,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def run_repo_contract_checks(
    repo_root: Path,
    *,
    persist_cache: bool = True,
    changed_files: set[str] | None = None,
    baseline_sources: dict[str, str] | None = None,
    baseline_dir: Path | None = None,
) -> dict[str, Any]:
    """Run service-scoped HTTP, Python signature, and TSX/JSX prop counterexample checks."""
    from blastradius.config_io import read_contained_config_bytes
    from blastradius.contract_checks import (
        ContractFinding,
        check_http_contract_diffs,
        check_jsx_prop_contracts,
        check_python_signature_contracts,
        summarize_contract_findings,
    )
    from blastradius.http_wrapper_trace import trace_http_wrapper_calls
    from blastradius.indexer import ContractEndpoint, index_repo
    from blastradius.resolver import _resolve_ts_module_file, resolve_references
    from blastradius.service_ownership import build_ownership_index

    from blastradius.snapshot_service import ensure_graph_state
    from blastradius.head_snapshot_cache import load_head_resolved_snapshot
    from blastradius.snapshot_service import _collect_config_hashes, _digest_pairs
    from blastradius.snapshot_service import cached_graph_state

    targets = set(changed_files or ())
    pre_git_checked = False
    pre_git_discovery_failed = False
    if baseline_dir is None and baseline_sources is None and not targets:
        git_bin = shutil.which("git")
        if git_bin is not None:
            pre_git_checked = True
            status_ok, status_targets = _collect_git_status_targets(git_bin, repo_root)
            if status_ok:
                targets.update(status_targets)
                head_ok = _git_commit_exists(git_bin, repo_root)
                if not targets and head_ok:
                    return summarize_contract_findings([], unknown_scope_count=0)
                pre_git_discovery_failed = not head_ok
            else:
                pre_git_discovery_failed = True

    gl_state = None
    if baseline_dir is None and baseline_sources is None and not pre_git_discovery_failed:
        from blastradius.incremental_check import prepare_graphless_check_state

        gl_state = prepare_graphless_check_state(repo_root, targets, _load_git_head_source)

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
        curr_facts = graph._file_facts
        curr_res = graph.resolution
        ownership = graph._ownership_index

        base_sources = {}
        base_facts = None
        base_root = repo_root
        unknown_scope = len(stale)
        unreadable_findings = []
        discovery_failed = baseline_dir is not None and not baseline_dir.is_dir()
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
            cand_facts.set_override(rel, _parse_text_facts(rel, txt))
        base_facts = cand_facts
    elif gl_state is None and baseline_dir is None:
        git_bin = shutil.which("git")
        if pre_git_checked:
            discovery_failed = pre_git_discovery_failed and not targets
        else:
            discovery_failed = not targets and git_bin is None
            if not targets and git_bin is not None:
                status_ok, status_targets = _collect_git_status_targets(git_bin, repo_root)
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
                    cand_facts.set_override(rel, _parse_text_facts(rel, head_txt))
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

    curr_server_eps = mounted_server_endpoints(
        _contract_fact_values(curr_facts), curr_res.resolved_routes
    )
    if getattr(curr_res, "has_traced_http_calls", False):
        traced_calls = list(curr_res.traced_http_calls)
    else:
            curr_facts_dict = (
                curr_facts if isinstance(curr_facts, dict) else dict(curr_facts)
            )
            traced_calls = trace_http_wrapper_calls(
                curr_facts,
                lambda sf, mod: _resolve_ts_module_file(sf, mod, curr_facts_dict, []),
                repo_root=repo_root,
            )
    client_override_keys = {
        (ep.file, ep.line, ep.symbol) for ep in curr_res.extra_client_endpoints
    }
    suppressed_sites = set(getattr(curr_res, "suppressed_client_sites", ()))
    for tc in traced_calls:
        if tc.receiver == "fetch" and tc.status == "indeterminate":
            suppressed_sites.add((tc.file, tc.line))
    curr_client_eps: list[ContractEndpoint] = list(curr_res.extra_client_endpoints)
    for facts in _contract_fact_values(curr_facts):
        for ep in facts.contract_endpoints:
            if ep.role == "client" and (
                ep.protocol != "http"
                or (
                    (ep.file, ep.line, ep.symbol) not in client_override_keys
                    and (ep.file, ep.line) not in suppressed_sites
                )
            ):
                curr_client_eps.append(ep)

    base_ownership_init: Any = None
    base_res_init: Any = None
    base_ownership = base_ownership_init
    base_res = base_res_init
    base_server_eps: tuple[ContractEndpoint, ...] | None = None
    if gl_state is not None:
        base_ownership_val = gl_state.base_ownership
        base_res_val = gl_state.base_res
        base_server_eps = mounted_server_endpoints(
            _contract_fact_values(gl_state.base_facts), base_res_val.resolved_routes
        )
        base_ownership = base_ownership_val
        base_res = base_res_val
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
        cached = cached_graph_state(repo_root)
        baseline_loaded = None
        if scoped_baseline is not None and cached is not None:
            config_digest = _digest_pairs(_collect_config_hashes(repo_root).items())
            baseline_loaded = load_head_resolved_snapshot(
                repo_root, cached[2], scoped_baseline, config_digest,
            )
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
            base_res = resolve_references(
                base_facts_dict,
                repo_root=base_root,
                restrict_call_sources=scoped_baseline,
                reuse_nextjs=curr_res if scoped_baseline is not None and not ts_changed else None,
            )
        if scoped_baseline is not None and not _baseline_needs_ownership(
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

    findings: list[ContractFinding] = list(unreadable_findings)
    if discovery_failed:
        findings.append(ContractFinding(
            "baseline", "indeterminate", ".", 1, "no_baseline_available", {}
        ))
    findings.extend(
        check_http_contract_diffs(
            base_server_eps,
            curr_server_eps,
            tuple(curr_client_eps),
            ownership,
            traced_calls,
            baseline_ownership_index=base_ownership,
            rewrite_evidence=getattr(curr_res, "client_rewrite_evidence", None),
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

    py_consumers: dict[str, str] = {}
    ts_consumers: dict[str, str] = {}
    ts_all_sources: dict[str, str] = {}
    aliases_by_file: dict[str, dict[str, tuple[str, str]]] = {}
    extra_jsx_producers: set[str] = set()
    if base_sources:
        curr_file_keys = set(curr_facts)
        deleted_files = set(base_sources) - curr_file_keys
        candidate_files = collect_contract_candidate_files(
            targets, base_sources, curr_res, base_res, curr_file_keys
        )
        aliases_by_file = _collect_import_aliases(
            curr_facts, curr_res, deleted_files, candidate_files=candidate_files
        )
        if base_facts is not None and base_res is not None:
            _preserve_deleted_producer_aliases(
                aliases_by_file,
                _collect_import_aliases(base_facts, base_res, candidate_files=candidate_files),
                curr_facts,
            )

        base_ts_targets = {f for f in base_sources if f.endswith((".ts", ".tsx", ".d.ts"))}
        changed_py = {r for r in base_sources if r.endswith(".py")}
        changed_jsx = {r for r in base_sources if r.endswith((".tsx", ".jsx"))}
        if base_ts_targets:
            for prod in sorted(candidate_files & curr_file_keys):
                if not prod.endswith((".tsx", ".jsx")) or prod in changed_jsx:
                    continue
                cfacts = curr_facts[prod]
                if any(
                    (
                        tgt := _resolve_ts_module_file(prod, imp.module, curr_facts, [])
                    )
                    is not None
                    and tgt in base_ts_targets
                    for imp in cfacts.imports
                ):
                    extra_jsx_producers.add(prod)
        all_jsx_producers = changed_jsx | extra_jsx_producers

        needed_py: set[str] = set(changed_py)
        needed_ts_consumers: set[str] = set(all_jsx_producers)
        for cfile, mp in aliases_by_file.items():
            if cfile not in curr_facts:
                continue
            if cfile.endswith(".py") and any(tgt in changed_py for _, (tgt, _) in mp.items()):
                needed_py.add(cfile)
            elif cfile.endswith((".tsx", ".jsx")) and any(
                tgt in all_jsx_producers for _, (tgt, _) in mp.items()
            ):
                needed_ts_consumers.add(cfile)

        needed_ts_types: set[str] = set(all_jsx_producers) | {
            f for f in base_ts_targets if f in curr_facts
        }
        frontier = list(needed_ts_types)
        for _ in range(2):
            nxt: list[str] = []
            for tf in frontier:
                for facts_map in (curr_facts, base_facts):
                    if facts_map is None:
                        continue
                    tfacts = facts_map.get(tf)
                    if tfacts is None:
                        continue
                    for imp in tfacts.imports:
                        tgt = _resolve_ts_module_file(tf, imp.module, curr_facts, [])
                        if tgt is not None and tgt in curr_facts and tgt not in needed_ts_types:
                            needed_ts_types.add(tgt)
                            nxt.append(tgt)
            frontier = nxt

        for rel in sorted(needed_py | needed_ts_consumers | needed_ts_types):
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
            if rel in needed_ts_types or rel in needed_ts_consumers:
                ts_all_sources[rel] = source_text
            if rel in needed_ts_consumers:
                ts_consumers[rel] = source_text

    old_type_sources = {**ts_all_sources, **base_sources}
    checked_jsx: set[str] = set()
    for rel, old_txt in sorted(base_sources.items()):
        if rel.endswith(".py"):
            new_txt = py_consumers.get(rel, "")
            if rel not in curr_facts or rel in py_consumers:
                findings.extend(
                    check_python_signature_contracts(
                        rel, old_txt, new_txt, py_consumers, aliases_by_file
                    )
                )
        elif rel.endswith((".tsx", ".jsx")):
            new_txt = ts_consumers.get(rel, "")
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
                    )
                )

    for prod in sorted(extra_jsx_producers):
        if prod in checked_jsx or prod not in ts_consumers:
            continue
        findings.extend(
            check_jsx_prop_contracts(
                prod,
                ts_consumers[prod],
                ts_consumers[prod],
                ts_consumers,
                aliases_by_file,
                old_type_sources=old_type_sources,
                new_type_sources=ts_all_sources,
            )
        )

    if gl_state is not None and hasattr(gl_state.base_facts, "close"):
        gl_state.base_facts.close()
    return summarize_contract_findings(findings, unknown_scope_count=unknown_scope)
