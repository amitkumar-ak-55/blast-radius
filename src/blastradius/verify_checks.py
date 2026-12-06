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


def _load_git_head_facts(repo_root: Path, rel_file: str) -> FileFacts | None:
    """Parse HEAD version of rel_file in memory when no pre-edit snapshot exists."""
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
        text = proc.stdout.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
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
