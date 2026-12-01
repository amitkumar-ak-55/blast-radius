"""High-level query functions: line mapping, blast radius, callers, type definitions."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from blastradius.graph import CONFIDENCE_ORDER, BlastGraph
from blastradius.indexer import module_path_for_file

DEFAULT_CAP = 50


def canonicalize_output(value: Any) -> Any:
    """Recursively sort dict keys so serialized JSON output is identical on every OS."""
    if isinstance(value, dict):
        return {str(k): canonicalize_output(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [canonicalize_output(item) for item in value]
    return value


def canonicalize_dict(value: dict[str, Any]) -> dict[str, Any]:
    """Return a top-level dict whose nested keys are sorted recursively."""
    return {str(k): canonicalize_output(v) for k, v in sorted(value.items())}


def resolve_contained_path(raw_path: str, repo_root: Path) -> Path:
    """Resolve raw_path within repo_root after symlink resolution or raise ValueError."""
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        raise ValueError("Path must not be empty")
    root_resolved = repo_root.resolve()
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        candidate = root_resolved / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ValueError(f"Path resolves outside repo_root: {raw_path}")
    return resolved


def normalize_rel_filepath(filepath: str, repo_root: Path | None = None) -> str:
    """Normalize and validate filepath as a POSIX path inside repo_root."""
    if repo_root is not None:
        root_resolved = repo_root.resolve()
        resolved = resolve_contained_path(filepath, root_resolved)
        rel = resolved.relative_to(root_resolved).as_posix()
        if rel in ("", "."):
            raise ValueError(f"Expected a file path inside repo_root, got {filepath!r}")
        return rel

    raw = filepath.strip().replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw or Path(raw).is_absolute() or ".." in PurePosixPath(raw).parts:
        raise ValueError(f"Path must be relative to repo_root: {filepath!r}")
    return raw


def normalize_scope(scope: str, repo_root: Path | None = None) -> str:
    """Validate and normalize query scope ('repo' or relative POSIX directory/file path)."""
    cleaned = scope.strip() if scope else "repo"
    if not cleaned or cleaned == "repo":
        return "repo"
    if repo_root is not None:
        root_resolved = repo_root.resolve()
        resolved = resolve_contained_path(cleaned, root_resolved)
        rel = resolved.relative_to(root_resolved).as_posix()
        return "repo" if rel == "." else rel
    return normalize_rel_filepath(cleaned, None)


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
            for span, sym in sorted(enclosing, key=lambda item: (item[0], item[1])):
                if span == min_span and sym not in seen:
                    seen.add(sym)
                    matched.append(sym)

    if not matched and graph.has_module(posix_file):
        mod_qn = module_path_for_file(posix_file)
        matched.append(mod_qn)

    return matched


def _compute_blast_radius_full(
    file_path: str,
    modified_lines: int | list[int] | str,
    graph: BlastGraph,
    repo_root: Path | None = None,
) -> tuple[str, list[str], list[dict[str, Any]], list[Any], list[Any]]:
    """Compute uncapped blast radius entities for reuse by query and risk tools."""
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
    test_files = graph.find_test_files(source_defs, affected_objs)
    return posix_file, source_defs, source_definitions, affected_objs, test_files


def compute_blast_radius(
    file_path: str,
    modified_lines: int | list[int] | str,
    graph: BlastGraph,
    cap: int = DEFAULT_CAP,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Compute the transitive blast radius for modified lines in a file."""
    if cap < 1:
        raise ValueError(f"cap must be >= 1, got {cap}")
    _, _, source_definitions, affected_objs, test_files = _compute_blast_radius_full(
        file_path, modified_lines, graph, repo_root=repo_root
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

    result: dict[str, Any] = {
        "affected": capped_affected,
        "source_definitions": source_definitions,
        "test_files": test_file_dicts,
        "total_affected": total_affected,
        "truncated": truncated,
    }
    return canonicalize_dict(result)


def _scope_matches(caller_file: str, scope: str) -> bool:
    """Filter callers by normalized scope ('repo' or relative POSIX path)."""
    if not scope or scope == "repo":
        return True
    norm = scope.strip().replace("\\", "/").lstrip("./")
    return caller_file == norm or caller_file.startswith(norm.rstrip("/") + "/")


def get_symbol_callers_result(
    symbol_name: str,
    graph: BlastGraph,
    scope: str = "repo",
    cap: int = DEFAULT_CAP,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Return callers of a symbol, grouped by definition when ambiguous."""
    if not symbol_name or not symbol_name.strip():
        raise ValueError("symbol_name must not be empty")
    if cap < 1:
        raise ValueError(f"cap must be >= 1, got {cap}")
    norm_scope = normalize_scope(scope, repo_root)

    definitions = graph.find_definitions(symbol_name)

    def_dicts = [
        {
            "file": defn.file,
            "kind": defn.kind,
            "line": defn.line_start,
            "name": defn.name,
        }
        for defn in definitions
    ]

    all_callers: list[dict[str, Any]] = []
    seen_sites: set[tuple[str, str, str | None, int]] = set()

    for defn in definitions:
        for caller in graph.get_callers(defn.name):
            if not _scope_matches(caller.file, norm_scope):
                continue
            site_key = (defn.name, caller.file, caller.enclosing_function, caller.line)
            if site_key in seen_sites:
                continue
            seen_sites.add(site_key)
            all_callers.append({
                "confidence": caller.confidence,
                "definition": defn.name,
                "enclosing_function": caller.enclosing_function,
                "file": caller.file,
                "line": caller.line,
                "snippet": caller.snippet,
            })

    # Sort by confidence -> file -> line BEFORE truncating.
    all_callers.sort(
        key=lambda c: (
            CONFIDENCE_ORDER.get(c["confidence"], 99),
            c["file"],
            c["line"],
            c["definition"],
            c["enclosing_function"] or "",
        )
    )

    total = len(all_callers)
    truncated = total > cap
    capped = all_callers[:cap]

    grouped: dict[str, list[dict[str, Any]]] = {}
    for c in capped:
        grouped.setdefault(c["definition"], []).append(c)

    result: dict[str, Any] = {
        "ambiguous": len(definitions) > 1,
        "callers": capped,
        "definitions": def_dicts,
        "grouped_callers": dict(sorted(grouped.items())),
        "symbol": symbol_name,
        "total_callers": total,
        "truncated": truncated,
    }
    return canonicalize_dict(result)


def get_type_definition_result(
    symbol_name: str,
    graph: BlastGraph,
    cap: int = DEFAULT_CAP,
) -> dict[str, Any]:
    """Return signature, first docstring line, decorators, and annotations without body."""
    if not symbol_name or not symbol_name.strip():
        raise ValueError("symbol must not be empty")
    if cap < 1:
        raise ValueError(f"cap must be >= 1, got {cap}")
    definitions = graph.find_definitions(symbol_name)
    truncated = len(definitions) > cap

    def_dicts = [
        {
            "base_classes": defn.base_classes,
            "decorators": [f"@{d}" for d in defn.decorators],
            "docstring": defn.docstring,
            "file": defn.file,
            "kind": defn.kind,
            "line": defn.line_start,
            "name": defn.short_name,
            "parameter_annotations": dict(sorted(defn.parameter_annotations.items())),
            "qualified_name": defn.name,
            "return_annotation": defn.return_annotation,
            "signature": defn.signature,
        }
        for defn in definitions[:cap]
    ]

    result: dict[str, Any] = {
        "definitions": def_dicts,
        "symbol": symbol_name,
        "truncated": truncated,
    }
    return canonicalize_dict(result)
