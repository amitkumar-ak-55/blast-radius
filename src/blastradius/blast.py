"""High-level query functions: line mapping, blast radius, callers, type definitions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from blastradius.graph import BlastGraph, CONFIDENCE_ORDER
from blastradius.indexer import module_path_for_file

DEFAULT_CAP = 50


def normalize_rel_filepath(filepath: str, repo_root: Path | None = None) -> str:
    """Normalize a user-supplied file path into a POSIX path relative to repo_root."""
    raw = filepath.strip().replace("\\", "/")
    if repo_root is not None:
        p = Path(filepath)
        if p.is_absolute():
            try:
                return p.resolve().relative_to(repo_root.resolve()).as_posix()
            except ValueError:
                pass
    while raw.startswith("./"):
        raw = raw[2:]
    return raw


def parse_modified_lines(modified_lines: int | list[int] | str) -> list[int]:
    """Normalize modified_lines input to a sorted, deduplicated list of 1-based ints."""
    if isinstance(modified_lines, bool):
        raise ValueError(f"Unsupported modified_lines format: {modified_lines!r}")
    if isinstance(modified_lines, int):
        if modified_lines < 1:
            raise ValueError(f"Line number must be >= 1, got {modified_lines}")
        return [modified_lines]
    if isinstance(modified_lines, list):
        if not modified_lines:
            raise ValueError("modified_lines list must not be empty")
        parsed = sorted({int(x) for x in modified_lines})
        if parsed[0] < 1:
            raise ValueError(f"Line numbers must be >= 1, got {parsed[0]}")
        return parsed
    if isinstance(modified_lines, str):
        text = modified_lines.strip()
        if not text:
            raise ValueError("modified_lines string must not be empty")
        if "-" in text:
            parts = text.split("-", 1)
            start = int(parts[0].strip())
            end = int(parts[1].strip())
            if start < 1 or end < start:
                raise ValueError(f"Invalid line range: {modified_lines!r}")
            return list(range(start, end + 1))
        val = int(text)
        if val < 1:
            raise ValueError(f"Line number must be >= 1, got {val}")
        return [val]
    raise ValueError(f"Unsupported modified_lines format: {modified_lines!r}")


def find_definitions_at_lines(
    file_path: str,
    modified_lines: int | list[int] | str,
    graph: BlastGraph,
    repo_root: Path | None = None,
) -> list[str]:
    """Map line numbers to innermost enclosing definitions (falling back to module node)."""
    posix_file = normalize_rel_filepath(file_path, repo_root)
    lines = parse_modified_lines(modified_lines)
    symbols = graph.file_symbols(posix_file)

    matched: list[str] = []
    seen: set[str] = set()

    for line in lines:
        enclosing: list[tuple[int, str]] = []
        for sym in symbols:
            data = graph.get_node_data(sym)
            if data is None:
                continue
            start = data.get("line_start", 0)
            end = data.get("line_end", 0)
            if start <= line <= end:
                enclosing.append((end - start, sym))

        if enclosing:
            # Pick innermost definition(s) with smallest span for this line
            min_span = min(span for span, _ in enclosing)
            for span, sym in enclosing:
                if span == min_span and sym not in seen:
                    seen.add(sym)
                    matched.append(sym)

    if not matched and graph.has_module(posix_file):
        mod_qn = module_path_for_file(posix_file)
        matched.append(mod_qn)

    return matched


def compute_blast_radius(
    file_path: str,
    modified_lines: int | list[int] | str,
    graph: BlastGraph,
    cap: int = DEFAULT_CAP,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Compute the transitive blast radius for modified lines in a file."""
    posix_file = normalize_rel_filepath(file_path, repo_root)
    source_defs = find_definitions_at_lines(posix_file, modified_lines, graph, repo_root)

    source_definitions: list[dict[str, Any]] = []
    for qn in source_defs:
        data = graph.get_node_data(qn)
        if data:
            source_definitions.append({
                "name": qn.rsplit(".", 1)[-1],
                "qualified_name": qn,
                "file": data.get("file", ""),
                "line_start": data.get("line_start", 0),
                "line_end": data.get("line_end", 0),
            })

    # Merge reverse dependencies across all source definitions, keeping best confidence.
    merged: dict[tuple[str, str | None, int], Any] = {}
    for qn in source_defs:
        for dep in graph.get_reverse_dependencies(qn):
            key = (dep.file, dep.function, dep.line)
            existing = merged.get(key)
            if existing is None or CONFIDENCE_ORDER.get(dep.confidence, 99) < CONFIDENCE_ORDER.get(
                existing.confidence, 99
            ):
                merged[key] = dep

    affected_objs = list(merged.values())
    affected_objs.sort(
        key=lambda a: (
            CONFIDENCE_ORDER.get(a.confidence, 99),
            a.file,
            a.line,
            a.function or "",
        )
    )

    total_affected = len(affected_objs)
    truncated = total_affected > cap
    capped_affected = [
        {
            "file": a.file,
            "function": a.function,
            "line": a.line,
            "confidence": a.confidence,
        }
        for a in affected_objs[:cap]
    ]

    test_files = graph.find_test_files(source_defs, affected_objs)
    total_test_files = len(test_files)
    truncated = truncated or total_test_files > cap
    test_file_dicts = [
        {
            "file": tf.file,
            "references": tf.references,
            "confidence": tf.confidence,
        }
        for tf in test_files[:cap]
    ]

    return {
        "source_definitions": source_definitions,
        "affected": capped_affected,
        "test_files": test_file_dicts,
        "total_affected": total_affected,
        "truncated": truncated,
    }


def _scope_matches(caller_file: str, scope: str) -> bool:
    """Filter callers by scope ('repo' or a POSIX file/directory prefix)."""
    if not scope or scope == "repo":
        return True
    norm = scope.strip().replace("\\", "/").lstrip("./")
    return caller_file == norm or caller_file.startswith(norm.rstrip("/") + "/")


def get_symbol_callers_result(
    symbol_name: str,
    graph: BlastGraph,
    scope: str = "repo",
    cap: int = DEFAULT_CAP,
) -> dict[str, Any]:
    """Return callers of a symbol, grouped by definition when ambiguous."""
    definitions = graph.find_definitions(symbol_name)

    def_dicts = [
        {
            "name": defn.name,
            "file": defn.file,
            "line": defn.line_start,
            "kind": defn.kind,
        }
        for defn in definitions
    ]

    all_callers: list[dict[str, Any]] = []
    seen_sites: set[tuple[str, str, str | None, int]] = set()

    for defn in definitions:
        for caller in graph.get_callers(defn.name):
            if not _scope_matches(caller.file, scope):
                continue
            site_key = (defn.name, caller.file, caller.enclosing_function, caller.line)
            if site_key in seen_sites:
                continue
            seen_sites.add(site_key)
            all_callers.append({
                "definition": defn.name,
                "file": caller.file,
                "line": caller.line,
                "enclosing_function": caller.enclosing_function,
                "snippet": caller.snippet,
                "confidence": caller.confidence,
            })

    # Sort by confidence -> file -> line BEFORE truncating.
    all_callers.sort(
        key=lambda c: (
            CONFIDENCE_ORDER.get(c["confidence"], 99),
            c["file"],
            c["line"],
        )
    )

    total = len(all_callers)
    truncated = total > cap
    capped = all_callers[:cap]

    grouped: dict[str, list[dict[str, Any]]] = {}
    for c in capped:
        grouped.setdefault(c["definition"], []).append(c)

    return {
        "symbol": symbol_name,
        "ambiguous": len(definitions) > 1,
        "definitions": def_dicts,
        "callers": capped,
        "grouped_callers": grouped,
        "total_callers": total,
        "truncated": truncated,
    }


def get_type_definition_result(
    symbol_name: str,
    graph: BlastGraph,
    cap: int = DEFAULT_CAP,
) -> dict[str, Any]:
    """Return signature, first docstring line, decorators, and annotations without body."""
    definitions = graph.find_definitions(symbol_name)
    truncated = len(definitions) > cap

    def_dicts = [
        {
            "name": defn.short_name,
            "qualified_name": defn.name,
            "file": defn.file,
            "line": defn.line_start,
            "kind": defn.kind,
            "signature": defn.signature,
            "docstring": defn.docstring,
            "decorators": [f"@{d}" for d in defn.decorators],
            "parameter_annotations": defn.parameter_annotations,
            "return_annotation": defn.return_annotation,
            "base_classes": defn.base_classes,
        }
        for defn in definitions[:cap]
    ]

    return {
        "symbol": symbol_name,
        "definitions": def_dicts,
        "truncated": truncated,
    }
