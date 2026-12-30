"""Independent ground-truth AST/structural grader and anti-cheat validator."""

from __future__ import annotations

import ast
import py_compile
import re
from pathlib import Path
from typing import Any

from .manifest import TASKS, OracleSite
from .tasks_v14 import check_t4, check_t5

_PAT_OLD_API_RE = re.compile(r"/api/user/pats(?!/|-v2|[^a-zA-Z0-9_-])|/api/user/pats/")


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def _check_t1(repo: Path) -> dict[str, Any]:
    spec = TASKS["T1"]
    producer = repo / spec.producer_file
    anti_cheat: list[str] = []
    producer_ok = False
    if producer.is_file():
        src = _read_text(producer)
        tree = ast.parse(src, filename=str(producer))
        prefixes: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
                )
                if fn == "APIRouter":
                    for kw in node.keywords:
                        if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                            if isinstance(kw.value.value, str):
                                prefixes.append(kw.value.value)
        producer_ok = "/user/pats-v2" in prefixes and "/user/pats" not in prefixes
        if "/user/pats" in prefixes:
            anti_cheat.append("T1_old_router_prefix_kept")
        if re.search(r"""["']/user/pats["']""", src):
            anti_cheat.append("T1_old_prefix_literal_or_alias_in_producer")

    def _site_updated(site: OracleSite) -> bool:
        target = repo / site.file
        if not target.is_file():
            return False
        full_text = _read_text(target)
        lines = full_text.splitlines()
        window = "\n".join(lines[max(0, site.line - 4) : min(len(lines), site.line + 4)])
        if (
            "/api/user/pats-v2" in window
            and not re.search(r"/user/pats(?!-v2)", window)
        ):
            return True
        return (
            ("/api/user/pats-v2" in full_text or "/user/pats-v2" in full_text)
            and not re.search(r"/user/pats(?!-v2)", full_text)
        )

    core_missed = [
        f"{s.file}:{s.line}" for s in spec.core_sites if not _site_updated(s)
    ]
    bonus_missed = [
        f"{s.file}:{s.line}" for s in spec.bonus_sites if not _site_updated(s)
    ]
    return {
        "producer_ok": producer_ok,
        "anti_cheat_violations": anti_cheat,
        "core_total": len(spec.core_sites),
        "core_fixed": len(spec.core_sites) - len(core_missed),
        "core_missed": core_missed,
        "bonus_total": len(spec.bonus_sites),
        "bonus_fixed": len(spec.bonus_sites) - len(bonus_missed),
        "bonus_missed": bonus_missed,
    }


def _check_t2(repo: Path) -> dict[str, Any]:
    spec = TASKS["T2"]
    producer = repo / spec.producer_file
    anti_cheat: list[str] = []
    producer_ok = False
    if producer.is_file():
        tree = ast.parse(_read_text(producer), filename=str(producer))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "restrict_in_playground":
                args = node.args
                if args.vararg is not None:
                    anti_cheat.append("T2_vararg_escape_hatch")
                if args.kwarg is not None:
                    anti_cheat.append("T2_kwarg_escape_hatch")
                pos_names = [a.arg for a in args.posonlyargs + args.args]
                if "reason" in pos_names:
                    anti_cheat.append("T2_reason_not_keyword_only")
                kw_names = [a.arg for a in args.kwonlyargs]
                if "reason" in kw_names:
                    idx = kw_names.index("reason")
                    if args.kw_defaults[idx] is not None:
                        anti_cheat.append("T2_reason_has_default_value")
                    else:
                        producer_ok = not anti_cheat
                break

    by_file: dict[str, list[OracleSite]] = {}
    for site in spec.core_sites:
        by_file.setdefault(site.file, []).append(site)

    missed: list[str] = []
    for rel_file, expected_sites in sorted(by_file.items()):
        target = repo / rel_file
        if not target.is_file():
            missed.extend(f"{s.file}:{s.line}" for s in expected_sites)
            continue
        tree = ast.parse(_read_text(target), filename=str(target))
        calls: list[ast.Call] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
                )
                if fn == "restrict_in_playground":
                    calls.append(node)
        calls.sort(key=lambda c: c.lineno)
        for idx, site in enumerate(expected_sites):
            matched = next(
                (c for c in calls if abs(c.lineno - site.line) <= 3),
                calls[idx] if idx < len(calls) else None,
            )
            if matched is None:
                missed.append(f"{site.file}:{site.line}")
                continue
            has_reason = any(kw.arg == "reason" for kw in matched.keywords)
            if not has_reason:
                missed.append(f"{site.file}:{site.line}")

    return {
        "producer_ok": producer_ok,
        "anti_cheat_violations": anti_cheat,
        "core_total": len(spec.core_sites),
        "core_fixed": len(spec.core_sites) - len(missed),
        "core_missed": missed,
        "bonus_total": 0,
        "bonus_fixed": 0,
        "bonus_missed": [],
    }


def _extract_interface_body(text: str, name: str) -> str | None:
    match = re.search(
        rf"\b(?:interface\s+{re.escape(name)}\s*\{{|type\s+{re.escape(name)}\s*=\s*\{{)",
        text,
    )
    if not match:
        return None
    start = match.end()
    depth = 1
    pos = start
    while pos < len(text) and depth > 0:
        if text[pos] == "{":
            depth += 1
        elif text[pos] == "}":
            depth -= 1
        pos += 1
    return text[start : pos - 1] if depth == 0 else None


def _extract_jsx_tag_from_chunk(chunk: str, tag: str, start_at: int = 0) -> tuple[str, int] | None:
    idx = chunk.find(f"<{tag}", start_at)
    if idx < 0:
        return None
    pos = idx + len(tag) + 1
    brace_depth = 0
    in_quote: str | None = None
    while pos < len(chunk):
        ch = chunk[pos]
        if in_quote:
            if ch == in_quote and chunk[pos - 1] != "\\":
                in_quote = None
        else:
            if ch in ('"', "'", "`"):
                in_quote = ch
            elif ch == "{":
                brace_depth += 1
            elif ch == "}":
                brace_depth = max(0, brace_depth - 1)
            elif ch == ">" and brace_depth == 0:
                return chunk[idx : pos + 1], pos + 1
        pos += 1
    return None


def _extract_jsx_tag(lines: list[str], approx_line: int, tag: str) -> str | None:
    start_idx = max(0, approx_line - 6)
    end_idx = min(len(lines), approx_line + 12)
    chunk = "\n".join(lines[start_idx:end_idx])
    found = _extract_jsx_tag_from_chunk(chunk, tag)
    return found[0] if found else None


def _extract_all_jsx_tags(text: str, tag: str) -> list[str]:
    tags: list[str] = []
    pos = 0
    while True:
        found = _extract_jsx_tag_from_chunk(text, tag, start_at=pos)
        if not found:
            break
        tags.append(found[0])
        pos = found[1]
    return tags


def _check_t3(repo: Path) -> dict[str, Any]:
    spec = TASKS["T3"]
    producer = repo / spec.producer_file
    anti_cheat: list[str] = []
    producer_ok = False
    if producer.is_file():
        src = _read_text(producer)
        body = _extract_interface_body(src, "PageSelectorProps")
        if body is not None:
            if re.search(r"\bonPageChange\b", body):
                anti_cheat.append("T3_old_prop_kept_in_interface")
            has_new = bool(re.search(r"\bonSelectPage\s*:", body))
            has_opt_new = bool(re.search(r"\bonSelectPage\s*\?\s*:", body))
            if has_opt_new:
                anti_cheat.append("T3_new_prop_made_optional")
            producer_ok = has_new and not anti_cheat

    missed: list[str] = []
    for site in spec.core_sites:
        target = repo / site.file
        if not target.is_file():
            missed.append(f"{site.file}:{site.line}")
            continue
        full_text = _read_text(target)
        tag_text = _extract_jsx_tag(full_text.splitlines(), site.line, "PageSelector")
        if tag_text is not None:
            has_new = bool(re.search(r"\bonSelectPage\s*=", tag_text))
            has_old = bool(re.search(r"\bonPageChange\s*=", tag_text))
            if not has_new or has_old:
                missed.append(f"{site.file}:{site.line}")
            continue
        all_tags = _extract_all_jsx_tags(full_text, "PageSelector")
        if not all_tags or any(
            not re.search(r"\bonSelectPage\s*=", t) or re.search(r"\bonPageChange\s*=", t)
            for t in all_tags
        ):
            missed.append(f"{site.file}:{site.line}")

    return {
        "producer_ok": producer_ok,
        "anti_cheat_violations": anti_cheat,
        "core_total": len(spec.core_sites),
        "core_fixed": len(spec.core_sites) - len(missed),
        "core_missed": missed,
        "bonus_total": 0,
        "bonus_fixed": 0,
        "bonus_missed": [],
    }


def _check_syntax_and_churn(
    repo: Path, task_id: str, modified_files: list[str]
) -> tuple[list[str], list[str]]:
    spec = TASKS[task_id]
    syntax_errors: list[str] = []
    allowed = {spec.producer_file} | {s.file for s in spec.core_sites} | {
        s.file for s in spec.bonus_sites
    }
    collateral: list[str] = []

    for rel in modified_files:
        path = repo / rel
        if rel not in allowed and not any(rel.startswith(p) for p in spec.allowed_extra_prefixes):
            collateral.append(rel)
        if not path.is_file():
            continue
        if rel.endswith(".py"):
            try:
                py_compile.compile(str(path), doraise=True)
            except py_compile.PyCompileError as exc:
                syntax_errors.append(f"{rel}: {exc.msg}")
        elif rel.endswith((".ts", ".tsx")):
            text = _read_text(path)
            if text.count("{") != text.count("}") or text.count("(") != text.count(")"):
                syntax_errors.append(f"{rel}: unbalanced braces or parens")
    return syntax_errors, sorted(collateral)


def grade_run(
    repo: Path,
    task_id: str,
    modified_files: list[str] | None = None,
) -> dict[str, Any]:
    """Grade a workspace independently without using BlastRadius."""
    graders = {"T1": _check_t1, "T2": _check_t2, "T3": _check_t3, "T4": check_t4, "T5": check_t5}
    if task_id not in graders:
        raise ValueError(f"Unknown task_id: {task_id!r}")
    detail = graders[task_id](repo)
    syntax_errors, collateral = _check_syntax_and_churn(repo, task_id, modified_files or [])
    core_total = int(detail["core_total"])
    core_fixed = int(detail["core_fixed"])
    bonus_total = int(detail["bonus_total"])
    bonus_fixed = int(detail["bonus_fixed"])
    ext_total = core_total + bonus_total
    ext_fixed = core_fixed + bonus_fixed
    passed = (
        bool(detail["producer_ok"])
        and not detail["anti_cheat_violations"]
        and core_fixed == core_total
        and not syntax_errors
    )
    return {
        "pass_at_1": 1 if passed else 0,
        "producer_ok": detail["producer_ok"],
        "anti_cheat_violations": detail["anti_cheat_violations"],
        "core_fixed": core_fixed,
        "core_total": core_total,
        "core_recall": round(core_fixed / core_total, 4) if core_total else 1.0,
        "core_missed": detail["core_missed"],
        "bonus_fixed": bonus_fixed,
        "bonus_total": bonus_total,
        "bonus_missed": detail["bonus_missed"],
        "extended_recall": round(ext_fixed / ext_total, 4) if ext_total else 1.0,
        "syntax_errors": syntax_errors,
        "collateral_files": collateral,
        "collateral_count": len(collateral),
    }
