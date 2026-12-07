"""Diff containment guard, AST-diff change reconciliation, and CLI typechecker runner."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from blastradius.cache import load_pre_edit_snapshot
from blastradius.extractors.structured_types_inheritance import effective_types_for_file
from blastradius.graph import BlastGraph
from blastradius.indexer import (
    FileFacts,
    language_for_file,
    module_path_for_file,
    parse_file,
    parse_python_source,
)
from blastradius.verify_typecheck import TypecheckResult, execute_cli_typecheck

_BREAKING_AST_CHANGES: frozenset[str] = frozenset({
    "signature_changed",
    "pydantic_schema_breaking",
    "dataclass_schema_breaking",
    "jsx_props_changed",
    "symbol_deleted",
})


@dataclass(frozen=True)
class AstChangeClassification:
    """Deterministic classification of pre- vs post-edit AST changes for one file."""

    file: str
    actual_change: str
    queried_change_type: str | None
    queried_mutation_kind: str | None
    mismatch: bool
    source_basis: str


def _import_lines_for_facts(facts: FileFacts | None, file_path: Path | None = None) -> set[int]:
    """Return line numbers occupied by import statements (including multi-line blocks)."""
    lines_set: set[int] = set()
    if facts is not None:
        for imp in facts.imports:
            lines_set.add(imp.line)
    if file_path is not None and file_path.is_file():
        try:
            text_lines = (
                file_path.read_text(encoding="utf-8-sig")
                .replace("\r\n", "\n")
                .replace("\r", "\n")
                .splitlines()
            )
            in_delim = 0
            for idx, line in enumerate(text_lines, start=1):
                stripped = line.strip()
                if in_delim > 0:
                    lines_set.add(idx)
                    in_delim += stripped.count("(") + stripped.count("{")
                    in_delim -= stripped.count(")") + stripped.count("}")
                    in_delim = max(0, in_delim)
                elif idx in lines_set or stripped.startswith(("import ", "from ")):
                    lines_set.add(idx)
                    delta = (
                        stripped.count("(")
                        + stripped.count("{")
                        - stripped.count(")")
                        - stripped.count("}")
                    )
                    if delta > 0:
                        in_delim = delta
        except (OSError, UnicodeDecodeError):
            pass
    return lines_set


def check_diff_containment(
    diff_hunks: list[Any],
    targets: list[tuple[str, list[int]]],
    graph: BlastGraph,
    repo_root: Path,
) -> list[dict[str, Any]]:
    """Flag edits modifying >15 non-import lines outside targeted spans or sibling symbols."""
    target_map = dict(targets)
    warnings: list[dict[str, Any]] = []

    for hunk in diff_hunks:
        fpath = hunk.file
        if fpath not in target_map:
            continue
        snap = load_pre_edit_snapshot(repo_root, fpath)
        pre_facts: FileFacts | None = snap["facts"] if snap else graph._file_facts.get(fpath)
        edit_scope = snap.get("edit_scope") if snap else None

        allowed_spans: list[tuple[int, int]] = []
        target_symbols: set[str] = set()
        if isinstance(edit_scope, dict) and isinstance(edit_scope.get("editable_line_span"), list):
            span = edit_scope["editable_line_span"]
            if len(span) == 2:
                allowed_spans.append((int(span[0]), int(span[1])))
            if isinstance(edit_scope.get("target_symbol"), str):
                target_symbols.add(edit_scope["target_symbol"])
        elif pre_facts is not None:
            tlines = target_map[fpath]
            for defn in pre_facts.definitions:
                if defn.kind != "module" and any(
                    defn.line_start <= ln <= defn.line_end for ln in tlines
                ):
                    allowed_spans.append((defn.line_start, defn.line_end))
                    target_symbols.add(defn.qualified_name)

        if not allowed_spans:
            continue

        disk_file = repo_root / fpath
        import_lines = _import_lines_for_facts(pre_facts, disk_file)
        out_of_scope = [
            ln
            for ln in hunk.lines
            if ln not in import_lines and not any(s <= ln <= e for s, e in allowed_spans)
        ]
        if not out_of_scope:
            continue

        unrelated_touched: list[str] = []
        post_facts = parse_file(disk_file, repo_root) if disk_file.is_file() else pre_facts
        for facts_src in (pre_facts, post_facts):
            if facts_src is None:
                continue
            for defn in facts_src.definitions:
                if defn.kind == "module" or defn.qualified_name in target_symbols:
                    continue
                if any(defn.line_start <= ln <= defn.line_end for ln in out_of_scope):
                    if defn.qualified_name not in unrelated_touched:
                        unrelated_touched.append(defn.qualified_name)

        if len(out_of_scope) > 15 or unrelated_touched:
            warnings.append({
                "file": fpath,
                "out_of_scope_lines": sorted(out_of_scope),
                "unrelated_symbols_touched": sorted(unrelated_touched),
            })

    warnings.sort(key=lambda w: w["file"])
    return warnings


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


def _load_git_head_facts(repo_root: Path, rel_file: str) -> FileFacts | None:
    """Parse HEAD version of rel_file in memory when no pre-edit snapshot exists."""
    text = _load_git_head_source(repo_root, rel_file)
    if text is None:
        return None
    lines = text[:-1].split("\n") if text.endswith("\n") else (text.split("\n") if text else [])
    if language_for_file(rel_file) == "typescript":
        from blastradius.ts_parser import parse_ts_source

        return parse_ts_source(rel_file, text, lines)
    return parse_python_source(rel_file, text, lines)


def _classify_ast_diff(
    pre: FileFacts,
    post: FileFacts | None,
    target_lines: list[int] | None = None,
) -> str:
    """Deterministically classify AST differences between pre-edit and post-edit FileFacts."""
    if post is None:
        return "symbol_deleted"

    all_pre_defs: dict[tuple[str, int], Any] = {}
    pre_ord: dict[str, int] = {}
    for d in pre.definitions:
        if d.kind == "module":
            continue
        idx = pre_ord.get(d.qualified_name, 0)
        pre_ord[d.qualified_name] = idx + 1
        all_pre_defs[(d.qualified_name, idx)] = d

    all_post_defs: dict[tuple[str, int], Any] = {}
    post_ord: dict[str, int] = {}
    for d in post.definitions:
        if d.kind == "module":
            continue
        idx = post_ord.get(d.qualified_name, 0)
        post_ord[d.qualified_name] = idx + 1
        all_post_defs[(d.qualified_name, idx)] = d

    if target_lines:
        targeted_keys = {
            key
            for key, d in all_pre_defs.items()
            if any(d.line_start <= ln <= d.line_end for ln in target_lines)
        }
        pre_defs = (
            {key: d for key, d in all_pre_defs.items() if key in targeted_keys}
            if targeted_keys
            else all_pre_defs
        )
    else:
        pre_defs = all_pre_defs
    targeted_qns = {qn for qn, _ord in pre_defs}
    post_defs = all_post_defs

    for key in pre_defs:
        if key not in post_defs:
            return "symbol_deleted"

    # Dataclass / TypedDict / NamedTuple schema checks
    saw_dataclass_additive = False
    all_pre_st = effective_types_for_file(
        tuple(pre.structured_types), module_path_for_file(pre.file)
    )
    all_post_st = effective_types_for_file(
        tuple(post.structured_types), module_path_for_file(post.file)
    )
    pre_st = (
        {s: m for s, m in all_pre_st.items() if s in targeted_qns}
        if target_lines
        else all_pre_st
    )
    post_st = all_post_st
    for sym, s_pre in pre_st.items():
        s_post = post_st.get(sym)
        if s_post is None:
            return "symbol_deleted"
        if (
            s_pre.kind != s_post.kind
            or s_pre.bases != s_post.bases
            or s_pre.frozen != s_post.frozen
            or s_pre.kw_only != s_post.kw_only
            or s_pre.total != s_post.total
        ):
            return "dataclass_schema_breaking"
        pre_fields = {f.name: f for f in s_pre.fields}
        post_fields = {f.name: f for f in s_post.fields}
        for fname, f_pre in pre_fields.items():
            f_post = post_fields.get(fname)
            if f_post is None:
                return "dataclass_schema_breaking"
            if f_pre.annotation != f_post.annotation:
                return "dataclass_schema_breaking"
            if not f_pre.kw_only and f_post.kw_only:
                return "dataclass_schema_breaking"
            if not f_pre.required and f_post.required:
                return "dataclass_schema_breaking"
        pre_pos_req = [f.name for f in s_pre.fields if f.required and not f.kw_only]
        post_pos_req_existing = [
            f.name for f in s_post.fields if f.name in pre_fields and f.required and not f.kw_only
        ]
        if pre_pos_req != post_pos_req_existing:
            return "dataclass_schema_breaking"
        added_additive = False
        for fname, f_post in post_fields.items():
            if fname not in pre_fields:
                if s_post.kind == "named_tuple" or f_post.required or not f_post.has_default:
                    return "dataclass_schema_breaking"
                added_additive = True
        if added_additive:
            saw_dataclass_additive = True

    # Pydantic model schema checks (skip symbols already owned by structured_types)
    saw_pydantic_additive = False
    pre_pm = {
        m.model_symbol: m
        for m in pre.pydantic_models
        if m.model_symbol not in all_pre_st
        and (not target_lines or m.model_symbol in targeted_qns)
    }
    post_pm = {m.model_symbol: m for m in post.pydantic_models}
    for sym, m_pre in pre_pm.items():
        m_post = post_pm.get(sym)
        if m_post is None:
            return "symbol_deleted"
        pm_pre_fields = {f.name: f for f in m_pre.fields}
        pm_post_fields = {f.name: f for f in m_post.fields}
        for fname, pm_f_pre in pm_pre_fields.items():
            pm_f_post = pm_post_fields.get(fname)
            if pm_f_post is None:
                return "pydantic_schema_breaking"
            if pm_f_pre.annotation != pm_f_post.annotation or pm_f_pre.alias != pm_f_post.alias:
                return "pydantic_schema_breaking"
            if pm_f_pre.has_default and not pm_f_post.has_default:
                return "pydantic_schema_breaking"
        added_additive = False
        for fname, pm_f_post in pm_post_fields.items():
            if fname not in pm_pre_fields:
                if not pm_f_post.has_default:
                    return "pydantic_schema_breaking"
                added_additive = True
        if added_additive:
            saw_pydantic_additive = True

    # React JSX component prop changes
    pre_cp = {c.component_symbol: c for c in pre.component_props}
    post_cp = {c.component_symbol: c for c in post.component_props}
    for sym, c_pre in pre_cp.items():
        c_post = post_cp.get(sym)
        if c_post is not None and (
            c_pre.prop_names != c_post.prop_names or c_pre.props_type != c_post.props_type
        ):
            return "jsx_props_changed"

    for qn, d_pre in pre_defs.items():
        d_post = post_defs[qn]
        if (
            d_pre.signature != d_post.signature
            or d_pre.parameter_annotations != d_post.parameter_annotations
            or d_pre.return_annotation != d_post.return_annotation
        ):
            if pre.file.endswith((".tsx", ".jsx")) and d_pre.name[:1].isupper():
                return "jsx_props_changed"
            return "signature_changed"

    if saw_dataclass_additive:
        return "dataclass_schema_additive"
    if saw_pydantic_additive:
        return "pydantic_schema_additive"

    return "body_only"


def reconcile_change_types(
    targets: list[tuple[str, list[int]]],
    repo_root: Path,
) -> tuple[list[AstChangeClassification], bool]:
    """Compare pre-edit snapshots (or HEAD fallback) vs post-edit ASTs for all targets."""
    results: list[AstChangeClassification] = []
    needs_full_escalation = False

    for t_file, t_lines in targets:
        snap = load_pre_edit_snapshot(repo_root, t_file)
        if snap is not None:
            pre_facts: FileFacts | None = snap["facts"]
            q_change: str | None = str(snap["change_type"])
            q_mut: str | None = str(snap["mutation_kind"])
            basis = "pre_edit_snapshot"
        else:
            pre_facts = _load_git_head_facts(repo_root, t_file)
            q_change = None
            q_mut = None
            basis = "git_head_fallback"

        if pre_facts is None:
            continue

        disk_file = repo_root / t_file
        post_facts = parse_file(disk_file, repo_root) if disk_file.is_file() else None
        actual = _classify_ast_diff(pre_facts, post_facts, target_lines=t_lines or None)
        mismatch = bool(
            (q_change == "internal_body" or q_mut == "additive_compatible")
            and actual in _BREAKING_AST_CHANGES
        )
        if mismatch:
            needs_full_escalation = True
        results.append(
            AstChangeClassification(
                file=t_file,
                actual_change=actual,
                queried_change_type=q_change,
                queried_mutation_kind=q_mut,
                mismatch=mismatch,
                source_basis=basis,
            )
        )

    return results, needs_full_escalation


def run_cli_typecheck(
    repo_root: Path,
    relevant_files: set[str],
    *,
    enabled: bool = True,
) -> TypecheckResult:
    """Run optional read-only basedpyright/pyright and tsc on relevant files."""
    return execute_cli_typecheck(
        repo_root,
        relevant_files,
        enabled=enabled,
        which_fn=shutil.which,
        run_fn=subprocess.run,
    )


def _parse_text_facts(rel_file: str, text: str) -> FileFacts:
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = norm[:-1].split("\n") if norm.endswith("\n") else (norm.split("\n") if norm else [])
    if language_for_file(rel_file) == "typescript":
        from blastradius.ts_parser import parse_ts_source

        return parse_ts_source(rel_file, norm, lines)
    return parse_python_source(rel_file, norm, lines)


def _mounted_server_endpoints(
    facts_map: dict[str, FileFacts],
    res: Any,
) -> tuple[Any, ...]:
    eps: list[Any] = []
    for facts in facts_map.values():
        for ep in facts.contract_endpoints:
            if ep.role != "server":
                continue
            mounted = res.resolved_routes.get((ep.file, ep.line, ep.symbol))
            eps.extend(mounted if mounted else (ep,))
    return tuple(eps)


def _collect_import_aliases(
    facts_map: dict[str, FileFacts],
    res: Any,
    extra_target_files: set[str] | None = None,
) -> dict[str, dict[str, tuple[str, str]]]:
    from blastradius.indexer import module_path_for_file

    aliases: dict[str, dict[str, tuple[str, str]]] = {}
    for edge in res.edges:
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
                for edge in res.edges:
                    if (
                        edge.source_file == cfile
                        and edge.target_file
                        and edge.target_name.endswith(f".{orig}")
                    ):
                        aliases.setdefault(cfile, {})[loc] = (edge.target_file, orig)
    return aliases


def run_repo_contract_checks(
    repo_root: Path,
    *,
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

    curr_facts = index_repo(repo_root)
    curr_res = resolve_references(curr_facts, repo_root=repo_root)
    ownership = build_ownership_index(curr_facts, repo_root)

    base_sources: dict[str, str] = {}
    base_facts: dict[str, FileFacts] | None = None
    base_root = repo_root
    targets = set(changed_files or ())
    unknown_scope = 0
    unreadable_findings: list[ContractFinding] = []
    if baseline_dir is not None and baseline_dir.is_dir():
        base_root = baseline_dir
        base_facts = index_repo(baseline_dir)
        for rel in sorted(set(base_facts) | set(curr_facts)):
            cand = baseline_dir / rel
            if not cand.is_file():
                continue
            raw_b, r_err = read_contained_config_bytes(baseline_dir, cand)
            if raw_b is None:
                unknown_scope += 1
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
                unknown_scope += 1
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
    else:
        if not targets and (git_bin := shutil.which("git")) is not None:
            proc = subprocess.run(
                [git_bin, "-C", str(repo_root), "status", "--porcelain"],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    if len(line) > 3:
                        targets.add(line[3:].strip().replace("\\", "/"))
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

    curr_server_eps = _mounted_server_endpoints(curr_facts, curr_res)
    curr_client_eps: list[ContractEndpoint] = list(curr_res.extra_client_endpoints)
    for facts in curr_facts.values():
        for ep in facts.contract_endpoints:
            if ep.role == "client":
                curr_client_eps.append(ep)

    base_server_eps: tuple[ContractEndpoint, ...] | None = None
    base_ownership = None
    base_res = None
    if base_facts is not None:
        base_res = resolve_references(base_facts, repo_root=base_root)
        base_ownership = build_ownership_index(base_facts, base_root)
        base_server_eps = _mounted_server_endpoints(base_facts, base_res)

    traced_calls = trace_http_wrapper_calls(
        curr_facts,
        lambda sf, mod: _resolve_ts_module_file(sf, mod, curr_facts, []),
        repo_root=repo_root,
    )

    findings: list[ContractFinding] = list(unreadable_findings)
    findings.extend(
        check_http_contract_diffs(
            base_server_eps,
            curr_server_eps,
            tuple(curr_client_eps),
            ownership,
            traced_calls,
            baseline_ownership_index=base_ownership,
        )
    )

    if base_facts is None and targets:
        for rel in sorted(targets):
            if rel.endswith((".py", ".tsx", ".jsx")):
                unknown_scope += 1
                findings.append(
                    ContractFinding(
                        "baseline", "indeterminate", rel, 1, "no_baseline_available", {"file": rel}
                    )
                )

    py_consumers: dict[str, str] = {}
    ts_consumers: dict[str, str] = {}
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
        elif rel.endswith((".tsx", ".jsx")):
            ts_consumers[rel] = txt

    deleted_files = set(base_sources) - set(curr_facts)
    aliases_by_file = _collect_import_aliases(curr_facts, curr_res, deleted_files)
    if base_facts is not None and base_res is not None:
        base_aliases = _collect_import_aliases(base_facts, base_res, deleted_files)
        for cf, mp in base_aliases.items():
            for loc, tgt_pair in mp.items():
                aliases_by_file.setdefault(cf, {}).setdefault(loc, tgt_pair)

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
                findings.extend(
                    check_jsx_prop_contracts(
                        rel, old_txt, new_txt, ts_consumers, aliases_by_file
                    )
                )

    return summarize_contract_findings(findings, unknown_scope_count=unknown_scope)
