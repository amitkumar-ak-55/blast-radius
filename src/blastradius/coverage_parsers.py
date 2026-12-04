"""Format parsers for passive runtime coverage (.coverage SQLite, V8, and Istanbul JSON)."""

from __future__ import annotations

import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from blastradius.graph import is_test_file
from blastradius.indexer import Definition, FileFacts


def decode_numbits(blob: bytes) -> list[int]:
    """Decode a coverage.py SQLite little-endian line bitset into 1-based line numbers."""
    lines: list[int] = []
    for byte_idx, byte_val in enumerate(blob):
        if byte_val == 0:
            continue
        base = byte_idx * 8
        for bit in range(8):
            if byte_val & (1 << bit):
                ln = base + bit
                if ln > 0:
                    lines.append(ln)
    return lines


def resolve_repo_rel(raw_path: str, repo_root: Path) -> str | None:
    """Resolve a path or file:// URI inside repo_root and return POSIX relative path."""
    text = raw_path.strip()
    if not text:
        return None
    if text.startswith("file://"):
        parsed = urlparse(text)
        raw = unquote(parsed.path)
        if len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
            raw = raw[1:]
        text = raw
    candidate = Path(text.replace("\\", "/"))
    if not candidate.is_absolute():
        candidate = repo_root / candidate
    try:
        resolved = candidate.resolve()
        rel = resolved.relative_to(repo_root.resolve())
    except (OSError, ValueError):
        return None
    return rel.as_posix()


def innermost_symbol_for_line(defs: list[Definition], line: int) -> Definition | None:
    """Return the narrowest non-module Definition spanning ``line``."""
    matches = [d for d in defs if d.kind != "module" and d.line_start <= line <= d.line_end]
    if not matches:
        return None
    matches.sort(key=lambda d: (d.line_end - d.line_start, d.line_start, d.qualified_name))
    return matches[0]


def _extract_test_file_from_context(
    context_str: str,
    repo_root: Path,
    known_test_files: set[str],
) -> str | None:
    """Extract a contained test file POSIX path from a coverage context label."""
    if not context_str:
        return None
    head = context_str.split("|", 1)[0].strip()
    if not head:
        return None
    file_part = head.split("::", 1)[0].strip()
    rel = resolve_repo_rel(file_part, repo_root)
    if rel and (rel in known_test_files or is_test_file(rel)) and (repo_root / rel).is_file():
        return rel
    parts = [p for p in file_part.split(".") if p]
    for end in range(len(parts), 0, -1):
        mod_rel = "/".join(parts[:end]) + ".py"
        rel_match = resolve_repo_rel(mod_rel, repo_root)
        if (
            rel_match
            and (rel_match in known_test_files or is_test_file(rel_match))
            and (repo_root / rel_match).is_file()
        ):
            return rel_match
    return None


def parse_python_sqlite_coverage(
    cov_path: Path,
    cov_mtime: float,
    repo_root: Path,
    file_facts: dict[str, FileFacts],
    known_test_files: set[str],
    src_mtimes: dict[str, float],
) -> dict[str, dict[str, set[str]]]:
    """Read a Python ``.coverage`` SQLite DB and map source symbols to test files."""
    if not cov_path.is_file():
        return {}
    result: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    conn: sqlite3.Connection | None = None
    try:
        try:
            uri = cov_path.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        except (sqlite3.Error, ValueError):
            conn = sqlite3.connect(str(cov_path), timeout=1.0)
        cur = conn.cursor()
        tables = {
            row[0]
            for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "file" not in tables or "line_bits" not in tables:
            return {}
        file_rows = {
            int(row[0]): str(row[1]) for row in cur.execute("SELECT id, path FROM file").fetchall()
        }
        contexts: dict[int, str] = {}
        if "context" in tables:
            contexts = {
                int(row[0]): str(row[1])
                for row in cur.execute("SELECT id, context FROM context").fetchall()
            }
        bit_rows = cur.execute("SELECT file_id, context_id, numbits FROM line_bits").fetchall()
    except sqlite3.Error as exc:
        print(f"[blastradius] warning: cannot read .coverage sqlite: {exc}", file=sys.stderr)
        return {}
    finally:
        if conn is not None:
            conn.close()

    for file_id, context_id, blob in bit_rows:
        raw_src = file_rows.get(int(file_id))
        if not raw_src or not isinstance(blob, (bytes, bytearray)):
            continue
        src_rel = resolve_repo_rel(raw_src, repo_root)
        if not src_rel or src_rel not in file_facts or src_rel in known_test_files:
            continue
        if src_mtimes.get(src_rel, 0.0) > cov_mtime + 1e-6:
            continue
        test_file = _extract_test_file_from_context(
            contexts.get(int(context_id), ""), repo_root, known_test_files
        )
        if not test_file:
            continue
        defs = file_facts[src_rel].definitions
        for line_no in decode_numbits(bytes(blob)):
            sym = innermost_symbol_for_line(defs, line_no)
            if sym is not None:
                result[src_rel][sym.qualified_name].add(test_file)
    return result


def _offset_to_line(text: str, offset: int) -> int:
    """Convert a 0-based character offset to a 1-based line number."""
    clamped = max(0, min(offset, len(text)))
    return text.count("\n", 0, clamped) + 1


def parse_v8_report(
    payload: dict[str, Any],
    cov_mtime: float,
    repo_root: Path,
    file_facts: dict[str, FileFacts],
    known_test_files: set[str],
    src_mtimes: dict[str, float],
) -> dict[str, dict[str, set[str]]]:
    """Parse a NODE_V8_COVERAGE JSON payload into ``{src_file: {qname: {test_files}}}``."""
    scripts = payload.get("result")
    if not isinstance(scripts, list):
        return {}
    inferred_tests: set[str] = set()
    for key in ("testFile", "test_file"):
        val = payload.get(key)
        if isinstance(val, str) and (rel := resolve_repo_rel(val, repo_root)):
            inferred_tests.add(rel)

    if not inferred_tests:
        for script in scripts:
            if not isinstance(script, dict):
                continue
            rel = resolve_repo_rel(str(script.get("url", "")), repo_root)
            if not (rel and (rel in known_test_files or is_test_file(rel))):
                continue
            funcs = script.get("functions", [])
            has_hit = any(
                any(
                    isinstance(r, dict) and int(r.get("count", 0)) > 0
                    for r in fn.get("ranges", [])
                )
                for fn in funcs
                if isinstance(fn, dict)
            )
            if has_hit:
                inferred_tests.add(rel)

    if not inferred_tests:
        return {}

    result: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for script in scripts:
        if not isinstance(script, dict):
            continue
        src_rel = resolve_repo_rel(str(script.get("url", "")), repo_root)
        if not src_rel or src_rel not in file_facts or src_rel in known_test_files:
            continue
        if src_mtimes.get(src_rel, 0.0) > cov_mtime + 1e-6:
            continue
        try:
            text = (repo_root / src_rel).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        defs = file_facts[src_rel].definitions
        for fn in script.get("functions", []):
            if not isinstance(fn, dict):
                continue
            ranges = [
                r
                for r in fn.get("ranges", [])
                if isinstance(r, dict) and int(r.get("count", 0)) > 0
            ]
            if not ranges:
                continue
            fn_name = str(fn.get("functionName", "")).strip()
            line_no = _offset_to_line(text, int(ranges[0].get("startOffset", 0)))
            matched_sym = innermost_symbol_for_line(defs, line_no)
            if matched_sym is None and fn_name:
                matched_sym = next((d for d in defs if d.name == fn_name), None)
            if matched_sym is not None:
                result[src_rel][matched_sym.qualified_name].update(inferred_tests)
    return result


def parse_istanbul_report(
    payload: dict[str, Any],
    cov_mtime: float,
    repo_root: Path,
    file_facts: dict[str, FileFacts],
    known_test_files: set[str],
    src_mtimes: dict[str, float],
    default_test: str | None = None,
) -> dict[str, dict[str, set[str]]]:
    """Parse an Istanbul ``coverage-final.json`` object when test attribution exists."""
    result: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    top_test = resolve_repo_rel(str(payload.get("testFile", "")), repo_root) or default_test

    for raw_key, entry in payload.items():
        if raw_key in ("testFile", "test_file", "result") or not isinstance(entry, dict):
            continue
        src_rel = resolve_repo_rel(str(entry.get("path", raw_key)), repo_root)
        if not src_rel or src_rel not in file_facts or src_rel in known_test_files:
            continue
        if src_mtimes.get(src_rel, 0.0) > cov_mtime + 1e-6:
            continue

        tests_for_entry: set[str] = set()
        raw_tests = entry.get("testFiles") or (
            [entry.get("testFile")] if entry.get("testFile") else []
        )
        for tf in raw_tests:
            if isinstance(tf, str) and (tf_rel := resolve_repo_rel(tf, repo_root)):
                tests_for_entry.add(tf_rel)
        if not tests_for_entry and top_test:
            tests_for_entry.add(top_test)
        if not tests_for_entry:
            continue

        defs = file_facts[src_rel].definitions
        covered_lines: set[int] = set()
        fn_map = entry.get("fnMap", {})
        f_counts = entry.get("f", {})
        if isinstance(fn_map, dict) and isinstance(f_counts, dict):
            for fn_id, cnt in f_counts.items():
                if isinstance(cnt, int) and cnt > 0 and isinstance(fn_map.get(fn_id), dict):
                    meta = fn_map[fn_id]
                    ln = meta.get("line") or (
                        meta.get("decl", {}).get("start", {}).get("line")
                        if isinstance(meta.get("decl"), dict)
                        else None
                    )
                    if isinstance(ln, int) and ln > 0:
                        covered_lines.add(ln)
        stmt_map = entry.get("statementMap", {})
        s_counts = entry.get("s", {})
        if isinstance(stmt_map, dict) and isinstance(s_counts, dict):
            for st_id, cnt in s_counts.items():
                if isinstance(cnt, int) and cnt > 0 and isinstance(stmt_map.get(st_id), dict):
                    start = stmt_map[st_id].get("start")
                    if isinstance(start, dict) and isinstance(start.get("line"), int):
                        if start["line"] > 0:
                            covered_lines.add(start["line"])
        for ln in covered_lines:
            sym = innermost_symbol_for_line(defs, ln)
            if sym is not None:
                result[src_rel][sym.qualified_name].update(tests_for_entry)
    return result
