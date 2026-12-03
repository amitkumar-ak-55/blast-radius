"""Diff containment guard, AST-diff change reconciliation, and CLI typechecker runner."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from blastradius.blast import resolve_contained_path
from blastradius.cache import load_pre_edit_snapshot
from blastradius.graph import BlastGraph
from blastradius.indexer import (
    TS_EXTENSIONS,
    FileFacts,
    language_for_file,
    parse_file,
    parse_python_source,
)

_TSC_DIAG_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),\d+\):\s*(?P<severity>error|warning)\s+"
    r"(?P<code>TS\d+):\s*(?P<message>.+)$"
)
_BREAKING_AST_CHANGES: frozenset[str] = frozenset({
    "signature_changed",
    "pydantic_schema_breaking",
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


def _contain_rel(raw_path: str, repo_root: Path, base_dir: Path | None = None) -> str | None:
    root_res = repo_root.resolve()
    try:
        cand = Path(raw_path.strip().replace("\\", "/"))
        if not cand.is_absolute() and base_dir is not None:
            cand = base_dir / cand
        resolved = (
            cand.resolve()
            if cand.is_absolute()
            else resolve_contained_path(raw_path, root_res)
        )
        if not resolved.is_relative_to(root_res):
            return None
        rel = resolved.relative_to(root_res).as_posix()
        return None if rel in ("", ".") else rel
    except (ValueError, OSError):
        return None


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


def _classify_ast_diff(pre: FileFacts, post: FileFacts | None) -> str:
    """Deterministically classify AST differences between pre-edit and post-edit FileFacts."""
    if post is None:
        return "symbol_deleted"

    pre_defs = {d.qualified_name: d for d in pre.definitions if d.kind != "module"}
    post_defs = {d.qualified_name: d for d in post.definitions if d.kind != "module"}

    for qn in pre_defs:
        if qn not in post_defs:
            return "symbol_deleted"

    # Pydantic model schema checks
    pre_pm = {m.model_symbol: m for m in pre.pydantic_models}
    post_pm = {m.model_symbol: m for m in post.pydantic_models}
    for sym, m_pre in pre_pm.items():
        m_post = post_pm.get(sym)
        if m_post is None:
            return "symbol_deleted"
        pre_fields = {f.name: f for f in m_pre.fields}
        post_fields = {f.name: f for f in m_post.fields}
        for fname, f_pre in pre_fields.items():
            f_post = post_fields.get(fname)
            if f_post is None:
                return "pydantic_schema_breaking"
            if f_pre.annotation != f_post.annotation or f_pre.alias != f_post.alias:
                return "pydantic_schema_breaking"
            if f_pre.has_default and not f_post.has_default:
                return "pydantic_schema_breaking"
        added_additive = False
        for fname, f_post in post_fields.items():
            if fname not in pre_fields:
                if not f_post.has_default:
                    return "pydantic_schema_breaking"
                added_additive = True
        if added_additive:
            return "pydantic_schema_additive"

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

    return "body_only"


def reconcile_change_types(
    targets: list[tuple[str, list[int]]],
    repo_root: Path,
) -> tuple[list[AstChangeClassification], bool]:
    """Compare pre-edit snapshots (or HEAD fallback) vs post-edit ASTs for all targets."""
    results: list[AstChangeClassification] = []
    needs_full_escalation = False

    for t_file, _t_lines in targets:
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
        actual = _classify_ast_diff(pre_facts, post_facts)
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


def _find_nearest_tsconfig(repo_root: Path, ts_files: list[str]) -> Path | None:
    root_res = repo_root.resolve()
    for rel in ts_files:
        cur = (root_res / rel).parent
        while cur.is_relative_to(root_res):
            cand = cur / "tsconfig.json"
            if cand.is_file():
                return cand
            if cur == root_res:
                break
            cur = cur.parent
    root_cfg = root_res / "tsconfig.json"
    return root_cfg if root_cfg.is_file() else None


def run_cli_typecheck(
    repo_root: Path,
    relevant_files: set[str],
    *,
    enabled: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run optional read-only basedpyright/pyright and tsc on relevant files."""
    if not enabled:
        return [], []

    diagnostics: list[dict[str, Any]] = []
    notes: list[str] = []
    py_files = sorted(f for f in relevant_files if f.endswith(".py") and (repo_root / f).is_file())
    ts_files = sorted(
        f for f in relevant_files if f.endswith(TS_EXTENSIONS) and (repo_root / f).is_file()
    )

    if py_files:
        py_tool_name = ""
        py_bin = shutil.which("basedpyright")
        if py_bin is not None:
            py_tool_name = "basedpyright"
        else:
            py_bin = shutil.which("pyright")
            if py_bin is not None:
                py_tool_name = "pyright"

        if py_bin is not None:
            try:
                proc = subprocess.run(
                    [py_bin, "--outputjson", *py_files],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    check=False,
                )
                payload = json.loads(proc.stdout or "{}")
                for diag in payload.get("generalDiagnostics", []):
                    rel = _contain_rel(str(diag.get("file", "")), repo_root)
                    if rel is None or rel not in relevant_files:
                        continue
                    rng = diag.get("range", {})
                    start = rng.get("start", {}) if isinstance(rng, dict) else {}
                    line = int(start.get("line", 0)) + 1
                    diagnostics.append({
                        "file": rel,
                        "line": line,
                        "message": str(diag.get("message", "")).strip(),
                        "severity": str(diag.get("severity", "error")).lower(),
                        "tool": py_tool_name,
                    })
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
                notes.append(f"{py_tool_name} failed ({exc}); skipped Python typecheck")
        else:
            notes.append("basedpyright/pyright unavailable on PATH; skipped Python typecheck")

    if ts_files:
        tsc_bin = shutil.which("tsc")
        tsconfig = _find_nearest_tsconfig(repo_root, ts_files)
        if tsc_bin is not None and tsconfig is not None:
            try:
                proc = subprocess.run(
                    [tsc_bin, "--noEmit", "--pretty", "false"],
                    cwd=str(tsconfig.parent),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                    check=False,
                )
                combined_out = (proc.stdout or "") + "\n" + (proc.stderr or "")
                for raw_line in combined_out.splitlines():
                    m = _TSC_DIAG_RE.match(raw_line.strip())
                    if not m:
                        continue
                    rel = _contain_rel(m.group("file"), repo_root, base_dir=tsconfig.parent)
                    if rel is None or rel not in relevant_files:
                        continue
                    diagnostics.append({
                        "file": rel,
                        "line": int(m.group("line")),
                        "message": f"{m.group('code')}: {m.group('message').strip()}",
                        "severity": m.group("severity").lower(),
                        "tool": "tsc",
                    })
            except (OSError, subprocess.SubprocessError) as exc:
                notes.append(f"tsc failed ({exc}); skipped TypeScript typecheck")
        else:
            notes.append("tsc or tsconfig.json unavailable; skipped TypeScript typecheck")

    diagnostics.sort(key=lambda d: (d["file"], d["line"], d["tool"], d["message"]))
    return diagnostics, notes
