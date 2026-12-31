"""Claude PreToolUse (Edit/Write/MultiEdit) GPS & Stop hook (stdlib-only, fail-open)."""

from __future__ import annotations

import ast
import difflib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import zlib
from contextlib import closing
from pathlib import Path
from typing import Any

_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit"})
_SCHEMA_VERSION = "11"


def _resolve_root(payload: dict[str, Any], cwd: Path | None, file_path: str | None) -> Path | None:
    if cwd is not None:
        return cwd.resolve()
    raw_cwd = payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        p = Path(raw_cwd).resolve()
        if p.is_dir():
            return p
    if file_path:
        cur = Path(file_path).resolve().parent
        for parent in (cur, *cur.parents):
            if (parent / ".blastradius" / "cache.sqlite").is_file() or (parent / ".git").exists():
                return parent
    return Path(__file__).resolve().parents[2]


def _contained_rel_path(repo_root: Path, raw_file: str) -> tuple[Path, str] | None:
    try:
        cand = Path(raw_file)
        if not cand.is_absolute():
            cand = repo_root / cand
        resolved = cand.resolve()
        rel = resolved.relative_to(repo_root.resolve()).as_posix()
        return resolved, rel
    except (OSError, ValueError):
        return None


def _find_substring_ranges(text: str, needle: str) -> list[tuple[int, int]]:
    if not needle:
        return []
    idx = text.find(needle)
    if idx < 0:
        return []
    start_line = text.count("\n", 0, idx) + 1
    end_line = start_line + needle.count("\n")
    return [(start_line, end_line)]


def _edited_line_ranges(
    tool_name: str, tool_input: dict[str, Any], abs_path: Path
) -> list[tuple[int, int]]:
    if not abs_path.is_file():
        return []
    try:
        existing = abs_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return []
    if tool_name == "Edit":
        old_s = tool_input.get("old_string")
        return _find_substring_ranges(existing, old_s) if isinstance(old_s, str) else []
    if tool_name == "MultiEdit":
        edits = tool_input.get("edits")
        if not isinstance(edits, list):
            return []
        ranges: list[tuple[int, int]] = []
        for ed in edits:
            if isinstance(ed, dict) and isinstance(ed.get("old_string"), str):
                ranges.extend(_find_substring_ranges(existing, ed["old_string"]))
        return ranges
    if tool_name == "Write":
        new_s = tool_input.get("content")
        if not isinstance(new_s, str):
            return []
        old_lines = existing.splitlines()
        new_lines = new_s.splitlines()
        sm = difflib.SequenceMatcher(None, old_lines, new_lines)
        ranges = []
        for tag, i1, i2, _j1, _j2 in sm.get_opcodes():
            if tag != "equal":
                ranges.append((i1 + 1, max(i1 + 1, i2)))
        return ranges
    return []


def _read_target_index_ro(db_path: Path, rel_file: str) -> dict[str, Any] | None:
    if not db_path.is_file():
        return None
    try:
        with closing(
            sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.3)
        ) as conn:
            ver = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            if ver is None or str(ver[0]) != _SCHEMA_VERSION:
                return None
            row = conn.execute(
                "SELECT payload_zlib FROM target_index WHERE target_file = ?",
                (rel_file,),
            ).fetchone()
            if row is None:
                return None
        decoded = json.loads(zlib.decompress(bytes(row[0])).decode("utf-8"))
        return decoded if isinstance(decoded, dict) else None
    except (OSError, sqlite3.Error, zlib.error, ValueError):
        return None


def _ast_fallback_symbols(
    abs_path: Path, ranges: list[tuple[int, int]], defs: list[list[Any]]
) -> list[str]:
    if abs_path.suffix != ".py":
        return []
    try:
        tree = ast.parse(abs_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return []
    by_short = {str(d[1]): str(d[0]) for d in defs}
    matched: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            decs = getattr(node, "decorator_list", [])
            ls = decs[0].lineno if decs else node.lineno
            le = getattr(node, "end_lineno", node.lineno) or node.lineno
            if any(ls <= e and s <= le for s, e in ranges):
                qn = by_short.get(node.name)
                if qn and qn not in matched:
                    matched.append(qn)
    return matched


def _match_symbols_and_callers(
    row: dict[str, Any], ranges: list[tuple[int, int]], abs_path: Path
) -> list[tuple[str, list[list[Any]]]]:
    raw_files = row.get("files")
    raw_defs = row.get("defs")
    raw_routes = row.get("routes")
    raw_callers = row.get("callers")
    files: list[Any] = raw_files if isinstance(raw_files, list) else []
    defs: list[Any] = raw_defs if isinstance(raw_defs, list) else []
    routes: list[Any] = raw_routes if isinstance(raw_routes, list) else []
    callers_map: dict[str, Any] = raw_callers if isinstance(raw_callers, dict) else {}

    matched_syms: list[tuple[str, int]] = []
    for d in defs:
        if not isinstance(d, list) or len(d) < 5:
            continue
        qn, ls, le = str(d[0]), int(d[3]), int(d[4])
        if any(ls <= e and s <= le for s, e in ranges):
            matched_syms.append((qn, le - ls))
    matched_syms.sort(key=lambda x: (x[1], x[0]))
    sym_names = [s for s, _span in matched_syms]

    for rt in routes:
        if not isinstance(rt, list) or len(rt) < 4:
            continue
        method, path, r_sym, ep_line = str(rt[0]), str(rt[1]), str(rt[2]), int(rt[3])
        if any((ep_line - 1) <= e and s <= (ep_line + 5) for s, e in ranges):
            for cand in (r_sym, f"{method} {path}", path):
                if cand and cand not in sym_names:
                    sym_names.append(cand)

    if not sym_names:
        sym_names = _ast_fallback_symbols(abs_path, ranges, defs)

    out: list[tuple[str, list[list[Any]]]] = []
    for sym in sym_names:
        raw_list = callers_map.get(sym)
        if not isinstance(raw_list, list) or not raw_list:
            continue
        expanded: list[list[Any]] = []
        for item in raw_list:
            if not isinstance(item, list) or len(item) < 4:
                continue
            raw_idx = item[0]
            sf = (
                files[int(raw_idx)]
                if isinstance(raw_idx, int) and int(raw_idx) < len(files)
                else str(raw_idx)
            )
            conf = (
                "direct"
                if item[2] == "d"
                else ("via-import" if item[2] == "v" else str(item[2]))
            )
            expanded.append([sf, int(item[1]), conf])
        if expanded:
            out.append((sym, expanded))
    return out


def _read_one_line(repo_root: Path, rel_file: str, line: int) -> str:
    if line < 1:
        return ""
    try:
        p = (repo_root / rel_file).resolve()
        if not p.is_relative_to(repo_root.resolve()) or not p.is_file():
            return ""
        lines = p.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
        if line <= len(lines):
            return lines[line - 1].strip()[:100]
    except (OSError, ValueError):
        return ""
    return ""


def _filter_and_mark_seen(repo_root: Path, rel_file: str, syms: list[str]) -> list[str]:
    seen_path = repo_root / ".blastradius" / "pre_edit_seen.json"
    existing: list[str] = []
    if seen_path.is_file():
        try:
            loaded = json.loads(seen_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing = [str(x) for x in loaded]
        except (OSError, ValueError):
            existing = []
    seen_set = set(existing)
    fresh = [s for s in syms if f"{rel_file}::{s}" not in seen_set]
    if not fresh:
        return []
    for s in fresh:
        k = f"{rel_file}::{s}"
        if k not in seen_set:
            existing.append(k)
            seen_set.add(k)
    existing = existing[-200:]
    try:
        cache_dir = repo_root / ".blastradius"
        cache_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(cache_dir), prefix=".seen_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(existing, fh)
            os.replace(tmp, seen_path)
        except OSError:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except OSError:
        pass
    return fresh


def _evaluate_pre_tool_use(payload: dict[str, Any], cwd: Path | None) -> dict[str, Any] | None:
    tool_name = str(payload.get("tool_name", ""))
    if tool_name not in _EDIT_TOOLS:
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    raw_file = tool_input.get("file_path")
    if not isinstance(raw_file, str) or not raw_file.strip():
        return None
    root = _resolve_root(payload, cwd, raw_file)
    if root is None:
        return None
    contained = _contained_rel_path(root, raw_file)
    if contained is None:
        return None
    abs_path, rel_file = contained
    ranges = _edited_line_ranges(tool_name, tool_input, abs_path)
    if not ranges:
        return None
    row = _read_target_index_ro(root / ".blastradius" / "cache.sqlite", rel_file)
    if row is None:
        return None
    matched = _match_symbols_and_callers(row, ranges, abs_path)
    if not matched:
        return None
    fresh_syms = set(_filter_and_mark_seen(root, rel_file, [s for s, _ in matched]))
    if not fresh_syms:
        return None
    lines_out: list[str] = []
    for sym, callers in matched:
        if sym not in fresh_syms:
            continue
        lines_out.append(
            f"[BlastRadius Pre-Edit GPS] {rel_file} -> {sym} "
            f"has {len(callers)} confirmed caller(s):"
        )
        for sf, ln, conf in callers[:10]:
            snip = _read_one_line(root, sf, ln)
            lines_out.append(f"- {sf}:{ln} [{conf}] {snip}".rstrip())
        if len(callers) > 10:
            lines_out.append(
                f"... +{len(callers) - 10} more callers "
                "(call get_blast_radius(symbol=..., view='plan') for full edit order)"
            )
    text = "\n".join(lines_out)
    if len(text) > 1400:
        text = text[:1397] + "..."
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}


def evaluate_hook_payload(
    payload: dict[str, Any], *, cwd: Path | None = None
) -> dict[str, Any] | None:
    """Handle Claude ``PreToolUse`` GPS injection and ``Stop`` contract check."""
    event = payload.get("hook_event_name")
    if event == "PreToolUse":
        return _evaluate_pre_tool_use(payload, cwd)
    if event != "Stop" or payload.get("stop_hook_active"):
        return None
    root = cwd or Path(__file__).resolve().parents[2]
    launcher = root / ".blastradius/runtime/launcher.py"
    if not launcher.is_file():
        return None
    proc = subprocess.run(
        [sys.executable, str(launcher), "check", "--repo", str(root), "--json"],
        cwd=root,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 1:
        return None
    result = json.loads(proc.stdout)
    if result.get("overall_status") != "confirmed_break":
        return None
    for row in result["findings"]:
        if row["status"] == "confirmed_break":
            reason = f"{row['file']}:{row['line']} {row['kind']}: {row['reason']}"
            return {"decision": "block", "reason": reason}
    return None


def main() -> int:
    """Write hook output cleanly; fail open on any error."""
    try:
        payload = json.load(sys.stdin)
        if isinstance(payload, dict) and (result := evaluate_hook_payload(payload)):
            sys.stdout.write(json.dumps(result) + "\n")
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
