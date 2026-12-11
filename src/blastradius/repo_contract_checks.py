"""Compare baseline and working-tree contracts within the selected repository."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

from blastradius.cache import load_pre_edit_snapshot
from blastradius.indexer import FileFacts, language_for_file, parse_python_source
from blastradius.mounted_routes import mounted_server_endpoints


def _load_git_head_source(repo_root: Path, rel_file: str) -> str | None:
    """Read HEAD version of rel_file in memory when no pre-edit snapshot exists."""
    git_bin = shutil.which("git")
    if git_bin is None:
        return None
    try:
        proc = subprocess.run(
            [git_bin, "-C", str(repo_root), "show", f"HEAD:{rel_file}"],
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


def _collect_import_aliases(
    facts_map: dict[str, FileFacts],
    res: Any,
    extra_target_files: set[str] | None = None,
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
    all_files = (extra_target_files or set()) | set(facts_map)
    mod_to_file = {module_path_for_file(f): f for f in all_files}
    for cfile, cfacts in facts_map.items():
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

    graph, _, stale = ensure_graph_state(repo_root, persist_cache=persist_cache)
    curr_facts = graph._file_facts
    curr_res = graph.resolution
    ownership = build_ownership_index(curr_facts, repo_root)

    base_sources: dict[str, str] = {}
    base_facts: dict[str, FileFacts] | None = None
    base_root = repo_root
    targets = set(changed_files or ())
    unknown_scope = len(stale)
    unreadable_findings: list[ContractFinding] = []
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
        base_facts = dict(curr_facts)
        for rel, txt in base_sources.items():
            base_facts[rel] = _parse_text_facts(rel, txt)
    elif baseline_dir is None:
        git_bin = shutil.which("git")
        discovery_failed = not targets and git_bin is None
        if not targets and git_bin is not None:
            try:
                proc = subprocess.run(
                    [git_bin, "--no-optional-locks", "-C", str(repo_root),
                     "status", "--porcelain", "-z"],
                    capture_output=True, check=False, timeout=10,
                )
                discovery_failed = proc.returncode != 0
                if not discovery_failed:
                    entries = iter(proc.stdout.decode("utf-8").split("\0"))
                    for entry in entries:
                        if entry:
                            targets.add(entry[3:])
                            if "R" in entry[:2] or "C" in entry[:2]:
                                targets.add(next(entries))
            except (OSError, subprocess.SubprocessError, UnicodeError, StopIteration):
                discovery_failed = True
        if not discovery_failed and not targets:
            base_facts = curr_facts
        if targets:
            cand_facts = dict(curr_facts)
            found_any = False
            for rel in sorted(targets):
                head_txt = _load_git_head_source(repo_root, rel)
                if head_txt is not None:
                    base_sources[rel] = head_txt
                    cand_facts[rel] = _parse_text_facts(rel, head_txt)
                    found_any = True
                elif (snap := load_pre_edit_snapshot(repo_root, rel)) is not None:
                    cand_facts[rel] = snap["facts"]
                    found_any = True
            if found_any:
                base_facts = cand_facts

    curr_server_eps = mounted_server_endpoints(curr_facts.values(), curr_res.resolved_routes)
    traced_calls = trace_http_wrapper_calls(
        curr_facts,
        lambda sf, mod: _resolve_ts_module_file(sf, mod, curr_facts, []),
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
    for facts in curr_facts.values():
        for ep in facts.contract_endpoints:
            if ep.role == "client" and (
                ep.protocol != "http"
                or (
                    (ep.file, ep.line, ep.symbol) not in client_override_keys
                    and (ep.file, ep.line) not in suppressed_sites
                )
            ):
                curr_client_eps.append(ep)

    base_server_eps: tuple[ContractEndpoint, ...] | None = None
    base_ownership = None
    base_res = None
    if base_facts is not None:
        base_res = resolve_references(base_facts, repo_root=base_root)
        base_ownership = build_ownership_index(base_facts, base_root)
        base_server_eps = mounted_server_endpoints(base_facts.values(), base_res.resolved_routes)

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
    for rel in sorted(curr_facts):
        p = repo_root / rel
        if not p.is_file():
            continue
        try:
            txt = p.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            unknown_scope += 1
            continue
        if rel.endswith(".py"):
            py_consumers[rel] = txt
        elif rel.endswith((".ts", ".tsx", ".jsx", ".js")):
            ts_all_sources[rel] = txt
            if rel.endswith((".tsx", ".jsx")):
                ts_consumers[rel] = txt

    deleted_files = set(base_sources) - set(curr_facts)
    aliases_by_file = _collect_import_aliases(curr_facts, curr_res, deleted_files)
    if base_facts is not None and base_res is not None:
        base_aliases = _collect_import_aliases(base_facts, base_res, deleted_files)
        for cf, mp in base_aliases.items():
            for loc, tgt_pair in mp.items():
                aliases_by_file.setdefault(cf, {}).setdefault(loc, tgt_pair)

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

    base_ts_targets = {f for f in base_sources if f.endswith((".ts", ".tsx", ".d.ts"))}
    if base_ts_targets:
        for prod in sorted(ts_consumers):
            if prod in checked_jsx:
                continue
            cfacts = curr_facts.get(prod)
            if cfacts is None:
                continue
            if any(
                (tgt := _resolve_ts_module_file(prod, imp.module, curr_facts, [])) is not None
                and tgt in base_ts_targets
                for imp in cfacts.imports
            ):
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

    return summarize_contract_findings(findings, unknown_scope_count=unknown_scope)
