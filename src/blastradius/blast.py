"""High-level query functions: line mapping, blast radius, callers, type definitions."""

from __future__ import annotations

import ast
import json
import math
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from blastradius.call_sites import (
    CallSiteRecord,
    confirmed_site_count,
    merge_call_sites,
    site_to_dict,
)
from blastradius.graph import CONFIDENCE_ORDER, AffectedInfo, BlastGraph
from blastradius.indexer import module_path_for_file

DEFAULT_CAP = 50
DEFAULT_MAX_TOKENS = 3500
VALID_CHANGE_TYPES: tuple[str, ...] = (
    "internal_body",
    "signature",
    "return_type",
    "schema_or_dto",
    "jsx_prop",
    "rename",
    "delete",
)
VALID_MUTATION_KINDS: tuple[str, ...] = ("additive_compatible", "breaking_change")
_ADDITIVE_SCHEMA_EDGE_TYPES: frozenset[str] = frozenset({
    "call",
    "inheritance",
    "depends_inject",
    "api_contract",
    "structured_use",
})
_SEVERITY_RANK: dict[str, int] = {"high": 0, "medium": 1, "low": 2}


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
        if any(type(line) is not int for line in modified_lines):
            raise ValueError("modified_lines list items must be integers")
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

    if not matched:
        module_node = graph.module_node(posix_file)
        if module_node is not None:
            matched.append(module_node)

    return matched


def _estimate_tokens(payload: Any) -> int:
    """Estimate JSON token count deterministically using ceil(chars / 3.8)."""
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return math.ceil(len(raw) / 3.8)


def _read_lines_contained(
    repo_root: Path | None,
    posix_file: str,
    cache: dict[str, list[str]],
) -> list[str]:
    """Read lines of a contained repo file safely for snippet extraction."""
    if posix_file in cache:
        return cache[posix_file]
    if repo_root is None:
        cache[posix_file] = []
        return []
    try:
        resolved = resolve_contained_path(posix_file, repo_root)
        text = resolved.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        lines = text.splitlines()
    except (OSError, UnicodeDecodeError, ValueError):
        lines = []
    cache[posix_file] = lines
    return lines


def _compact_ast_snippet(
    repo_root: Path | None,
    posix_file: str,
    line_num: int,
    line_cache: dict[str, list[str]],
) -> str:
    """Return a compact <=5-line AST-centered snippet around line_num."""
    if line_num < 1 or repo_root is None:
        return ""
    lines = _read_lines_contained(repo_root, posix_file, line_cache)
    if not lines or line_num > len(lines):
        return ""
    start = max(1, line_num - 2)
    end = min(len(lines), line_num + 2)
    return "\n".join(lines[start - 1 : end])


def _module_bucket(posix_file: str) -> str:
    """Return directory/module bucket key for Layer 2 hub grouping."""
    parent = PurePosixPath(posix_file).parent.as_posix()
    return posix_file if parent in ("", ".") else parent


def _max_depth_for_change(change_type: str, mutation_kind: str) -> int:
    """Route graph traversal depth based on change_type and mutation_kind."""
    if change_type == "internal_body" or mutation_kind == "additive_compatible":
        return 2
    return 6


def _collect_lexical_rename_hits(
    graph: BlastGraph,
    posix_file: str,
    source_defs: list[str],
    merged: dict[tuple[Any, ...], Any],
) -> None:
    """Add scoped string-ref and mock matches for rename/delete queries."""
    source_displays = {graph.display_name(qn) for qn in source_defs}
    short_names = {qn.rsplit(".", 1)[-1] for qn in source_displays}
    file_stem = posix_file.rsplit(".", 1)[0]
    for fpath, facts in sorted(graph._file_facts.items()):
        mod_prefix = module_path_for_file(fpath)
        for sval, sln, enclosing in facts.string_refs:
            tail = sval.rsplit(".", 1)[-1]
            if sval in source_displays or tail in short_names:
                key = (fpath, enclosing or None, sln)
                if key not in merged:
                    qn = f"{mod_prefix}.{enclosing}" if enclosing else mod_prefix
                    merged[key] = AffectedInfo(
                        file=fpath,
                        function=enclosing or None,
                        qualified_name=qn,
                        line=sln,
                        depth=1,
                        confidence="name-match-only",
                        best_depth=1,
                        edge_type="string_ref",
                        callsite_file=fpath,
                        callsite_line=sln,
                        sites=[
                            CallSiteRecord(
                                confidence="name-match-only",
                                depth=1,
                                edge_type="string_ref",
                                file=fpath,
                                line=sln,
                            )
                        ],
                    )
        for mock in facts.mock_refs:
            target_module = mock.target_module.replace("\\", "/")
            if target_module.startswith("."):
                import posixpath

                target_module = posixpath.normpath(
                    posixpath.join(posixpath.dirname(fpath), target_module)
                )
            else:
                target_module = target_module.lstrip("/")
            if target_module in (file_stem, posix_file):
                key = (fpath, mock.enclosing_function or None, mock.line)
                if key not in merged:
                    qn = (
                        f"{mod_prefix}.{mock.enclosing_function}"
                        if mock.enclosing_function
                        else mod_prefix
                    )
                    merged[key] = AffectedInfo(
                        file=fpath,
                        function=mock.enclosing_function or None,
                        qualified_name=qn,
                        line=mock.line,
                        depth=1,
                        confidence="via-import",
                        best_depth=1,
                        edge_type="call",
                        callsite_file=fpath,
                        callsite_line=mock.line,
                        is_mock=True,
                        sites=[
                            CallSiteRecord(
                                confidence="via-import",
                                depth=1,
                                edge_type="call",
                                file=fpath,
                                line=mock.line,
                            )
                        ],
                    )


def _py_occurrence_spans(
    raw_bytes: bytes, target_names: set[str]
) -> tuple[dict[int, list[tuple[int, int]]], dict[int, list[tuple[int, int]]]]:
    """Return per-line UTF-8 byte spans for matching calls and refs in Python source."""
    calls_by_line: dict[int, list[tuple[int, int]]] = {}
    refs_by_line: dict[int, list[tuple[int, int]]] = {}
    if not target_names:
        return calls_by_line, refs_by_line
    try:
        text = raw_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        tree = ast.parse(text)
    except (UnicodeDecodeError, SyntaxError):
        return calls_by_line, refs_by_line
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = (
                fn.id
                if isinstance(fn, ast.Name)
                else (fn.attr if isinstance(fn, ast.Attribute) else "")
            )
            if name in target_names and node.end_col_offset is not None:
                calls_by_line.setdefault(node.lineno, []).append(
                    (node.col_offset, node.end_col_offset)
                )
        elif isinstance(node, ast.Name) and node.id in target_names and node.end_col_offset:
            refs_by_line.setdefault(node.lineno, []).append(
                (node.col_offset, node.end_col_offset)
            )
    return calls_by_line, refs_by_line


def _bytes_occurrence_spans(
    line_bytes: bytes, target_names: set[str]
) -> list[tuple[int, int]]:
    """Return UTF-8 byte spans for matching call/symbol occurrences in one line."""
    if not target_names or not line_bytes:
        return []
    alts = b"|".join(
        re.escape(n).encode("utf-8") for n in sorted(target_names, key=len, reverse=True)
    )
    pattern = re.compile(rb"\b(?:" + alts + rb")\b(?:\s*\([^()\r\n]*\))?")
    return [(m.start(), m.end()) for m in pattern.finditer(line_bytes)]


def _enrich_occurrence_spans(
    affected_objs: list[Any],
    source_definitions: list[dict[str, Any]],
    repo_root: Path | None,
) -> None:
    """Attach exact UTF-8 byte (start_col, end_col) spans and preserve same-line calls."""
    if repo_root is None:
        return
    target_names = {
        str(d["name"]) for d in source_definitions if isinstance(d.get("name"), str) and d["name"]
    }
    if not target_names:
        return
    root_resolved = repo_root.resolve()
    target_bytes = tuple(name.encode("utf-8") for name in target_names)
    alts = b"|".join(
        re.escape(n).encode("utf-8") for n in sorted(target_names, key=len, reverse=True)
    )
    byte_pattern = re.compile(rb"\b(?:" + alts + rb")\b(?:\s*\([^()\r\n]*\))?")
    raw_cache: dict[str, bytes | None] = {}
    py_cache: dict[
        str, tuple[dict[int, list[tuple[int, int]]], dict[int, list[tuple[int, int]]]]
    ] = {}
    lines_cache: dict[str, list[bytes]] = {}
    span_cache: dict[tuple[str, int, str], list[tuple[int, int]]] = {}

    dir_ok_cache: dict[str, bool] = {"": True}

    def _get_raw(rel: str) -> bytes | None:
        if rel not in raw_cache:
            try:
                if ".." in rel.split("/"):
                    raw_cache[rel] = None
                    return None
                parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
                pok = dir_ok_cache.get(parent)
                if pok is None:
                    cur = ""
                    pok = True
                    for seg in parent.split("/"):
                        cur = f"{cur}/{seg}" if cur else seg
                        cached_d = dir_ok_cache.get(cur)
                        if cached_d is None:
                            st_d = os.lstat(root_resolved / cur)
                            if stat.S_ISLNK(st_d.st_mode) or bool(
                                getattr(st_d, "st_file_attributes", 0) & 0x400
                            ):
                                cached_d = (root_resolved / cur).resolve().is_relative_to(
                                    root_resolved
                                )
                            else:
                                cached_d = stat.S_ISDIR(st_d.st_mode)
                            dir_ok_cache[cur] = cached_d
                        if not cached_d:
                            pok = False
                            break
                    dir_ok_cache[parent] = pok
                if not pok:
                    raw_cache[rel] = None
                    return None
                cand = root_resolved / rel
                st_f = os.lstat(cand)
                if stat.S_ISLNK(st_f.st_mode) or bool(
                    getattr(st_f, "st_file_attributes", 0) & 0x400
                ):
                    cand = cand.resolve()
                    if not cand.is_relative_to(root_resolved):
                        raw_cache[rel] = None
                        return None
                raw_cache[rel] = cand.read_bytes() if stat.S_ISREG(cand.stat().st_mode) else None
            except OSError:
                raw_cache[rel] = None
        return raw_cache[rel]

    for entry in affected_objs:
        sites = getattr(entry, "sites", None)
        if not sites:
            continue
        expanded: list[CallSiteRecord] = []
        changed = False
        for site in sites:
            if site.start_col is not None and site.end_col is not None:
                expanded.append(site)
                continue
            rel = site.file
            raw = raw_cache[rel] if rel in raw_cache else _get_raw(rel)
            if raw is None:
                expanded.append(site)
                continue
            cache_k = (rel, site.line, site.edge_type)
            spans = span_cache.get(cache_k)
            if spans is None:
                spans = []
                if rel.endswith(".py"):
                    if rel not in py_cache:
                        if any(tb in raw for tb in target_bytes):
                            py_cache[rel] = _py_occurrence_spans(raw, target_names)
                        else:
                            py_cache[rel] = ({}, {})
                    calls_map, refs_map = py_cache[rel]
                    spans = sorted(set(calls_map.get(site.line, [])))
                    if not spans and site.edge_type != "call":
                        spans = sorted(set(refs_map.get(site.line, [])))
                if not spans:
                    if rel not in lines_cache:
                        lines_cache[rel] = raw.splitlines()
                    file_lines = lines_cache[rel]
                    if 1 <= site.line <= len(file_lines):
                        lb = file_lines[site.line - 1]
                        if lb:
                            spans = [(m.start(), m.end()) for m in byte_pattern.finditer(lb)]
                span_cache[cache_k] = spans
            if spans:
                changed = True
                for s_col, e_col in spans:
                    expanded.append(
                        CallSiteRecord(
                            confidence=site.confidence,
                            depth=site.depth,
                            edge_type=site.edge_type,
                            file=rel,
                            line=site.line,
                            start_col=s_col,
                            end_col=e_col,
                        )
                    )
            else:
                expanded.append(site)
        if changed:
            entry.sites = merge_call_sites(expanded)


_APIR_PREFIX_RE = re.compile(r"""APIRouter\([^)]*prefix\s*=\s*["']([^"']+)["']""")
_OTHER_HTTP_VERB_RE = re.compile(
    r"""\.(?:post|put|patch|delete)\s*\(|method\s*[:=]\s*["'](?:POST|PUT|PATCH|DELETE)["']""",
    re.IGNORECASE,
)


def _is_router_prefix_route(repo_root: Path | None, posix_file: str, norm_route: str) -> bool:
    if repo_root is None:
        return False
    target = repo_root / posix_file
    if not target.is_file():
        return False
    try:
        src = target.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return False
    for m in _APIR_PREFIX_RE.finditer(src):
        if _norm_route_for_lookup(m.group(1)) == norm_route:
            return True
    return False


def augment_route_consumers(
    graph: BlastGraph,
    posix_file: str,
    resolved_route: Mapping[str, str] | None,
    repo_root: Path | None,
    sites: list[AffectedInfo],
) -> None:
    """Ensure route queries surface router-prefix and static URL/SWR-key consumers."""
    if not resolved_route:
        return
    req_method = str(resolved_route.get("method", "")).upper()
    raw_path = str(resolved_route.get("path", ""))
    norm_route = _norm_route_for_lookup(raw_path)
    if not norm_route or norm_route == "/":
        return

    is_prefix = _is_router_prefix_route(repo_root, posix_file, norm_route)
    seen: set[tuple[str, int]] = {(s.file, int(s.line)) for s in sites}

    def _add_site(file: str, line: int, symbol: str, snippet: str) -> None:
        if (file, line) in seen:
            return
        seen.add((file, line))
        sites.append(
            AffectedInfo(
                file=file,
                function=symbol,
                line=line,
                confidence="direct",
                depth=1,
                qualified_name=symbol,
                key=symbol,
                edge_type="api_contract",
                sites=[
                    CallSiteRecord(
                        confidence="direct",
                        depth=1,
                        edge_type="api_contract",
                        file=file,
                        line=line,
                    )
                ],
            )
        )

    api_norm = f"/api{norm_route}" if not norm_route.startswith("/api/") else norm_route
    for ep_norm, ep_items in sorted(graph._endpoints_by_norm_path.items()):
        matches_path = ep_norm == norm_route or ep_norm == api_norm
        if is_prefix and not matches_path:
            matches_path = (
                ep_norm.startswith(norm_route + "/") or ep_norm.startswith(api_norm + "/")
            )
        if not matches_path:
            continue
        for ep, _ in ep_items:
            if ep.role != "client" or ep.protocol != "http":
                continue
            if not is_prefix and req_method and ep.method.upper() != req_method:
                continue
            _add_site(
                ep.file,
                int(ep.line),
                ep.symbol or f"{ep.method.upper()} {ep.path}",
                f"{ep.method.upper()} {ep.path}",
            )

    if repo_root is not None:
        needles = (
            f'"{norm_route}',
            f"'{norm_route}",
            f"`{norm_route}",
            f'"{api_norm}',
            f"'{api_norm}",
            f"`{api_norm}",
        )
        for rel_file in sorted(graph._file_facts):
            if not rel_file.endswith((".ts", ".tsx", ".js", ".jsx")):
                continue
            p = repo_root / rel_file
            try:
                text = p.read_text(encoding="utf-8-sig", errors="ignore")
            except OSError:
                continue
            if norm_route not in text:
                continue
            for ln, line_txt in enumerate(text.splitlines(), 1):
                if norm_route not in line_txt:
                    continue
                if not any(nd in line_txt for nd in needles):
                    continue
                if not is_prefix and _OTHER_HTTP_VERB_RE.search(line_txt):
                    continue
                _add_site(rel_file, ln, f"{rel_file}:{ln}", line_txt.strip())

    sites.sort(
        key=lambda a: (CONFIDENCE_ORDER.get(a.confidence, 99), a.file, a.line, a.function or "")
    )


def _compute_blast_radius_full(
    file_path: str,
    modified_lines: int | list[int] | str,
    graph: BlastGraph,
    repo_root: Path | None = None,
    change_type: str = "signature",
    mutation_kind: str = "breaking_change",
) -> tuple[str, list[str], list[dict[str, Any]], list[Any], list[Any]]:
    """Compute uncapped blast radius entities for reuse by query and risk tools."""
    if change_type not in VALID_CHANGE_TYPES:
        raise ValueError(
            f"Unsupported change_type {change_type!r}; "
            f"expected one of {', '.join(VALID_CHANGE_TYPES)}"
        )
    if mutation_kind not in VALID_MUTATION_KINDS:
        raise ValueError(
            f"Unsupported mutation_kind {mutation_kind!r}; "
            f"expected one of {', '.join(VALID_MUTATION_KINDS)}"
        )

    posix_file = normalize_rel_filepath(file_path, repo_root)
    parsed_lines = tuple(parse_modified_lines(modified_lines))
    cache_key = (posix_file, parsed_lines, change_type, mutation_kind)
    cached = graph._prediction_cache.get(cache_key)
    if cached is not None:
        return cached  # type: ignore[return-value]

    source_defs = find_definitions_at_lines(posix_file, modified_lines, graph, repo_root)
    max_depth = _max_depth_for_change(change_type, mutation_kind)

    source_definitions: list[dict[str, Any]] = []
    for qn in source_defs:
        data = graph.get_node_data(qn)
        if data:
            display = graph.display_name(qn)
            source_definitions.append({
                "name": display.rsplit(".", 1)[-1],
                "qualified_name": display,
                "file": data.get("file", ""),
                "line_start": data.get("line_start", 0),
                "line_end": data.get("line_end", 0),
            })

    # Merge reverse dependencies across all source definitions, keeping best confidence.
    non_mod_defs = [
        qn
        for qn in source_defs
        if (graph.get_node_data(qn) or {}).get("kind") != "module"
    ]

    def _is_additive_schema_node(node_id: str) -> bool:
        key = graph.key_for_symbol(node_id)
        disp = graph.display_name(node_id)
        st = graph._structured_types_by_key.get(key) or graph._structured_types.get(disp)
        if st is not None and st.kind in ("dataclass", "typed_dict"):
            return True
        return key in graph._pydantic_models_by_key or disp in graph._pydantic_models

    is_additive_schema_target = bool(
        change_type == "schema_or_dto"
        and mutation_kind == "additive_compatible"
        and non_mod_defs
        and all(_is_additive_schema_node(qn) for qn in non_mod_defs)
    )
    eff_depth = 1 if is_additive_schema_target else max_depth
    eff_edge_types = _ADDITIVE_SCHEMA_EDGE_TYPES if is_additive_schema_target else None

    merged: dict[tuple[Any, ...], Any] = {}
    for qn in source_defs:
        for dep in graph.get_reverse_dependencies(
            qn, max_depth=eff_depth, allowed_edge_types=eff_edge_types
        ):
            key = (dep.key or dep.qualified_name, dep.file, dep.function, dep.line)
            existing = merged.get(key)
            if existing is None:
                merged[key] = dep
                continue
            combined_sites = merge_call_sites(existing.sites, dep.sites)
            if CONFIDENCE_ORDER.get(dep.confidence, 99) < CONFIDENCE_ORDER.get(
                existing.confidence, 99
            ):
                dep.sites = combined_sites
                merged[key] = dep
            else:
                existing.sites = combined_sites

    if change_type in ("rename", "delete"):
        _collect_lexical_rename_hits(graph, posix_file, source_defs, merged)

    affected_objs = list(merged.values())
    _enrich_occurrence_spans(affected_objs, source_definitions, repo_root)
    affected_objs.sort(
        key=lambda a: (
            CONFIDENCE_ORDER.get(a.confidence, 99),
            a.file,
            a.line,
            a.function or "",
        )
    )
    test_discovery_affected = affected_objs
    if is_additive_schema_target or mutation_kind == "additive_compatible":
        test_discovery_affected = [
            dep
            for qn in source_defs
            for dep in graph.get_reverse_dependencies(qn, max_depth=max(max_depth, 6))
        ]
    test_files = graph.find_test_files(source_defs, test_discovery_affected)
    result = (posix_file, source_defs, source_definitions, affected_objs, test_files)
    graph._prediction_cache[cache_key] = result
    return result


def _build_edit_scope(
    posix_file: str,
    source_defs: list[str],
    graph: BlastGraph,
) -> dict[str, Any] | None:
    """Return AST-scoped edit window when target is a single def inside a larger file."""
    if len(source_defs) != 1:
        return None
    qn = source_defs[0]
    data = graph.get_node_data(qn)
    if not data or data.get("kind") == "module":
        return None
    start = int(data.get("line_start", 0))
    end = int(data.get("line_end", 0))
    facts = graph._file_facts.get(posix_file)
    file_total_lines = facts.line_count if facts is not None else end
    symbol_loc = max(1, end - start + 1)
    if file_total_lines <= symbol_loc + 20:
        return None
    return {
        "advisory": f"Restrict edits to lines {start}-{end} and top-level imports.",
        "editable_line_span": [start, end],
        "file": posix_file,
        "file_total_lines": file_total_lines,
        "target_symbol": graph.display_name(qn),
    }


def _collect_scoped_blind_spots(
    posix_file: str,
    source_defs: list[str],
    affected_objs: list[Any],
    graph: BlastGraph,
) -> list[dict[str, Any]]:
    """Collect explicit blind spots in target file and Layer 1 affected files."""
    layer1_files = {a.file for a in affected_objs if getattr(a, "depth", 1) == 1}
    scoped_files = {posix_file} | layer1_files
    src_set = {graph.display_name(qn) for qn in source_defs}
    mod_qn = module_path_for_file(posix_file)

    spots: list[Any] = []
    for fpath in sorted(scoped_files):
        facts = graph._file_facts.get(fpath)
        if facts is None:
            continue
        for sp in facts.blind_spots:
            if fpath == posix_file and src_set and mod_qn not in src_set:
                if sp.enclosing_symbol not in src_set and sp.enclosing_symbol != mod_qn:
                    # Keep module-level spots or spots inside targeted symbols.
                    continue
            spots.append(sp)

    spots.sort(
        key=lambda s: (
            _SEVERITY_RANK.get(s.severity, 9),
            s.file,
            s.line,
            s.kind,
            s.enclosing_symbol,
        )
    )
    return [
        {
            "enclosing_symbol": s.enclosing_symbol,
            "file": s.file,
            "kind": s.kind,
            "line": s.line,
            "severity": s.severity,
            "snippet": s.snippet,
        }
        for s in spots
    ]


def _collect_boundary_violations(
    posix_file: str,
    affected_objs: list[Any],
    graph: BlastGraph,
) -> list[dict[str, Any]]:
    """Collect Next.js 'use client' -> server-only boundary violations relevant to the edit."""
    relevant = {posix_file} | {a.file for a in affected_objs}
    items: list[dict[str, Any]] = []
    for bv in graph._boundary_violations:
        if bv.client_file in relevant or bv.server_file in relevant:
            items.append({
                "client_file": bv.client_file,
                "import_chain": list(bv.import_chain),
                "reason": bv.reason,
                "server_file": bv.server_file,
                "severity": bv.severity,
            })
    return items


def _affected_entry(
    a: Any,
    *,
    snippet: str = "",
    include_sites: bool = False,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "confidence": a.confidence,
        "file": a.file,
        "function": a.function,
        "line": a.line,
    }
    if snippet:
        item["snippet"] = snippet
    if include_sites:
        sites = [
            site_to_dict(site, a.file)
            for site in getattr(a, "sites", [])
        ]
        if sites:
            item["sites"] = sites
    return item


def _confirmed_site_count(entry: Any) -> int:
    """Count confirmed exact call sites carried by one affected entry."""
    return confirmed_site_count(getattr(entry, "sites", []))


def _pack_two_tier_affected(
    affected_objs: list[Any],
    cap: int,
    max_tokens: int,
    base_payload: dict[str, Any],
    repo_root: Path | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool, int]:
    """Pack Layer 1 exact sites first, then Layer 2 directory groups under budget."""
    line_cache: dict[str, list[str]] = {}
    base_tokens = _estimate_tokens(base_payload)

    def _snippet_for(a: Any) -> str:
        ln = getattr(a, "callsite_line", 0) or a.line
        f = getattr(a, "callsite_file", "") or a.file
        return _compact_ast_snippet(repo_root, f, ln, line_cache)

    layer1 = [a for a in affected_objs if getattr(a, "depth", 1) == 1]
    layer2 = [a for a in affected_objs if getattr(a, "depth", 1) >= 2]

    # Fast path only when the fully enriched result (with Layer-1 sites + snippets) fits.
    if len(affected_objs) <= cap:
        enriched = [
            _affected_entry(
                a,
                snippet=_snippet_for(a) if getattr(a, "depth", 1) == 1 else "",
                include_sites=getattr(a, "depth", 1) == 1,
            )
            for a in affected_objs
        ]
        if _estimate_tokens({**base_payload, "affected": enriched}) <= max_tokens:
            return enriched, [], False, 0

    # Monotonic Layer-1 packing:
    # 1. Preserve Layer-1 breadth (bare entries up to cap),
    # 2. Upgrade kept Layer-1 entries with exact `sites` from remaining budget,
    # 3. Upgrade with AST snippets only from leftover budget.
    packed_layer1: list[tuple[Any, dict[str, Any]]] = []
    used_tokens = base_tokens
    omitted_direct_sites = 0

    for a in layer1:
        if len(packed_layer1) >= cap:
            omitted_direct_sites += _confirmed_site_count(a)
            continue
        bare_entry = _affected_entry(a)
        bare_cost = _estimate_tokens(bare_entry) + 1
        if used_tokens + bare_cost <= max_tokens:
            packed_layer1.append((a, bare_entry))
            used_tokens += bare_cost
        else:
            omitted_direct_sites += _confirmed_site_count(a)

    for idx, (a, entry) in enumerate(packed_layer1):
        site_count = _confirmed_site_count(a)
        if site_count == 0:
            continue
        sites_entry = _affected_entry(a, include_sites=True)
        delta = (_estimate_tokens(sites_entry) + 1) - (_estimate_tokens(entry) + 1)
        if used_tokens + delta <= max_tokens:
            packed_layer1[idx] = (a, sites_entry)
            used_tokens += delta
        else:
            omitted_direct_sites += site_count

    packed: list[dict[str, Any]] = []
    for a, entry in packed_layer1:
        if "sites" in entry or _confirmed_site_count(a) == 0:
            snippet = _snippet_for(a)
            if snippet:
                with_snip = _affected_entry(
                    a, snippet=snippet, include_sites=("sites" in entry)
                )
                delta = (_estimate_tokens(with_snip) + 1) - (_estimate_tokens(entry) + 1)
                if used_tokens + delta <= max_tokens:
                    entry = with_snip
                    used_tokens += delta
        packed.append(entry)

    overflow: list[Any] = []
    for a in layer2:
        if len(packed) >= cap:
            overflow.append(a)
            continue
        bare_entry = _affected_entry(a)
        cost = _estimate_tokens(bare_entry) + 1
        if used_tokens + cost <= max_tokens:
            packed.append(bare_entry)
            used_tokens += cost
        else:
            overflow.append(a)

    # Re-sort packed cleanly for deterministic output.
    packed.sort(
        key=lambda d: (
            CONFIDENCE_ORDER.get(d["confidence"], 99),
            d["file"],
            d["line"],
            d["function"] or "",
        )
    )

    groups: dict[str, list[Any]] = {}
    for a in overflow:
        groups.setdefault(_module_bucket(a.file), []).append(a)

    layer_2_modules = [
        {
            "count": len(items),
            "edge_types": sorted({getattr(i, "edge_type", "") or "call" for i in items}),
            "module": mod,
            "sample_symbols": sorted({i.qualified_name for i in items})[:5],
        }
        for mod, items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]
    if layer_2_modules:

        def _modules_fit(kept: int) -> bool:
            return _estimate_tokens(
                {
                    **base_payload,
                    "affected": packed,
                    "layer_2_modules": layer_2_modules[:kept],
                }
            ) <= max_tokens

        # Group tokens only grow as modules are appended, so the largest fitting
        # prefix is a binary search rather than one full re-estimate per drop.
        low, high = 0, len(layer_2_modules)
        best = 0
        while low <= high:
            mid = (low + high) // 2
            if _modules_fit(mid):
                best = mid
                low = mid + 1
            else:
                high = mid - 1
        layer_2_modules = layer_2_modules[: max(best, 1)]

    truncated = bool(
        omitted_direct_sites
        or overflow
        or len(packed) < len(affected_objs)
    )
    return packed, layer_2_modules, truncated, omitted_direct_sites


def compute_blast_radius(
    file_path: str,
    modified_lines: int | list[int] | str,
    graph: BlastGraph,
    cap: int = DEFAULT_CAP,
    repo_root: Path | None = None,
    change_type: str = "signature",
    mutation_kind: str = "breaking_change",
    max_tokens: int = DEFAULT_MAX_TOKENS,
    file_facts: Mapping[str, Any] | None = None,
    full_result: tuple[
        str, list[str], list[dict[str, Any]], list[Any], list[Any]
    ] | None = None,
) -> dict[str, Any]:
    """Compute the transitive blast radius with change routing, edit_scope, and 2-tier packing."""
    if cap < 1:
        raise ValueError(f"cap must be >= 1, got {cap}")
    if max_tokens < 1:
        raise ValueError(f"max_tokens must be >= 1, got {max_tokens}")

    if full_result is None:
        full_result = _compute_blast_radius_full(
            file_path,
            modified_lines,
            graph,
            repo_root=repo_root,
            change_type=change_type,
            mutation_kind=mutation_kind,
        )
    posix_file, source_defs, source_definitions, affected_objs, test_files = full_result

    if repo_root is not None and file_facts is not None:
        from blastradius.coverage_map import merge_runtime_coverage_tests

        test_files = merge_runtime_coverage_tests(
            repo_root,
            file_facts,
            source_defs,
            [a.key or a.qualified_name for a in affected_objs if a.key or a.qualified_name],
            test_files,
            graph=graph,
        )

    total_affected = len(affected_objs)
    total_test_files = len(test_files)
    test_file_dicts = [
        {
            "file": tf.file,
            "references": tf.references,
            "confidence": tf.confidence,
            "source": tf.source,
        }
        for tf in test_files[:cap]
    ]

    edit_scope = _build_edit_scope(posix_file, source_defs, graph)
    blind_spots = _collect_scoped_blind_spots(posix_file, source_defs, affected_objs, graph)
    boundary_violations = _collect_boundary_violations(posix_file, affected_objs, graph)

    affected_file_count = len({a.file for a in affected_objs})
    migration_advisory = (
        f"Breaking change touches {affected_file_count} files; prefer an expand-and-contract "
        "rollout (add compatible param/field, migrate callers by module, then remove legacy)."
        if (
            mutation_kind == "breaking_change"
            and change_type != "internal_body"
            and affected_file_count > 15
        )
        else None
    )

    base_payload: dict[str, Any] = {
        "blind_spots": blind_spots,
        "boundary_violations": boundary_violations,
        "change_type": change_type,
        "mutation_kind": mutation_kind,
        "source_definitions": source_definitions,
        "test_files": test_file_dicts,
        "total_affected": total_affected,
        "truncated": total_test_files > cap,
    }
    if edit_scope is not None:
        base_payload["edit_scope"] = edit_scope
    if migration_advisory is not None:
        base_payload["migration_advisory"] = migration_advisory

    packed_affected, layer_2_modules, aff_truncated, omitted_direct_sites = (
        _pack_two_tier_affected(
            affected_objs,
            cap=cap,
            max_tokens=max_tokens,
            base_payload=base_payload,
            repo_root=repo_root,
        )
    )

    result: dict[str, Any] = {
        **base_payload,
        "affected": packed_affected,
        "layer_2_modules": layer_2_modules,
        "omitted_direct_sites": omitted_direct_sites,
        "truncated": aff_truncated or (total_test_files > cap),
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
    ambiguous = len(definitions) > 1
    use_file_labels = len({defn.name for defn in definitions}) < len(definitions)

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
        label = f"{defn.file}::{defn.name}" if use_file_labels else defn.name
        callers = (
            graph.get_callers_for_node(graph.node_for_key(defn.key) or defn.key)
            if defn.key
            else graph.get_callers(defn.name)
        )
        for caller in callers:
            if not _scope_matches(caller.file, norm_scope):
                continue
            site_key = (label, caller.file, caller.enclosing_function, caller.line)
            if site_key in seen_sites:
                continue
            seen_sites.add(site_key)
            all_callers.append({
                "confidence": caller.confidence,
                "definition": label,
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
        "ambiguous": ambiguous,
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


def get_symbol_context_result(
    symbol: str,
    graph: BlastGraph,
    scope: str = "repo",
    include_body: bool = False,
    cap: int = DEFAULT_CAP,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Return signature, schema/JSX props, optional body, and callers for a symbol."""
    if not symbol or not symbol.strip():
        raise ValueError("symbol must not be empty")
    if cap < 1:
        raise ValueError(f"cap must be >= 1, got {cap}")

    callers_res = get_symbol_callers_result(
        symbol, graph, scope=scope, cap=cap, repo_root=repo_root
    )
    all_defs = graph.find_definitions(symbol)
    typedef_res = get_type_definition_result(symbol, graph, cap=cap)
    line_cache: dict[str, list[str]] = {}

    enriched_defs: list[dict[str, Any]] = []
    for idx, d in enumerate(typedef_res["definitions"]):
        entry = dict(d)
        qn = str(entry["qualified_name"])
        dkey = all_defs[idx].key if idx < len(all_defs) else ""
        pm = (
            graph._pydantic_models_by_key.get(dkey)
            if dkey
            else None
        ) or (graph._pydantic_models.get(qn) if not graph.is_ambiguous_display(qn) else None)
        if pm is not None:
            entry["pydantic_fields"] = [
                {
                    "alias": f.alias,
                    "annotation": f.annotation,
                    "has_default": f.has_default,
                    "line": f.line,
                    "name": f.name,
                }
                for f in pm.fields
            ]
            entry["from_attributes"] = pm.from_attributes
        st = (
            graph._structured_types_by_key.get(dkey)
            if dkey
            else None
        ) or (graph._structured_types.get(qn) if not graph.is_ambiguous_display(qn) else None)
        if st is not None:
            entry["structured_kind"] = st.kind
            entry["structured_fields"] = [
                {
                    "annotation": f.annotation,
                    "has_default": f.has_default,
                    "kw_only": f.kw_only,
                    "line": f.line,
                    "name": f.name,
                    "required": f.required,
                }
                for f in st.fields
            ]
        cp = (
            graph._component_props_by_key.get(dkey)
            if dkey
            else None
        ) or (graph._component_props.get(qn) if not graph.is_ambiguous_display(qn) else None)
        if cp is not None:
            entry["jsx_props"] = list(cp.prop_names)
            if cp.props_type:
                entry["jsx_props_type"] = cp.props_type
        if include_body and repo_root is not None:
            node_id = (
                (graph.node_for_key(dkey) if dkey else None)
                or graph._node_for_name_in_file(qn, str(entry["file"]))
            )
            node_data = graph.get_node_data(node_id) if node_id else None
            if node_data:
                lines = _read_lines_contained(repo_root, entry["file"], line_cache)
                ls = max(1, int(node_data.get("line_start", 1)))
                le = min(len(lines), int(node_data.get("line_end", ls)))
                if lines and ls <= len(lines):
                    entry["body"] = "\n".join(lines[ls - 1 : le])
        enriched_defs.append(entry)

    result: dict[str, Any] = {
        "ambiguous": callers_res["ambiguous"],
        "callers": callers_res["callers"],
        "definitions": enriched_defs,
        "grouped_callers": callers_res["grouped_callers"],
        "symbol": symbol,
        "total_callers": callers_res["total_callers"],
        "truncated": bool(callers_res["truncated"] or typedef_res["truncated"]),
    }
    return canonicalize_dict(result)


_HTTP_ROUTE_PREFIX_RE = re.compile(
    r"^(?:HTTP\s+)?(?:(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+)?(/.*)$",
    re.IGNORECASE,
)


def _norm_route_for_lookup(path: str) -> str:
    clean = path.split("?", 1)[0].strip()
    clean = re.sub(r"\{[^}]+\}", "{param}", clean)
    clean = re.sub(r":([A-Za-z_][A-Za-z0-9_]*)", "{param}", clean)
    return clean.rstrip("/") or "/"


def _is_segment_subsequence(needle: str, haystack: str) -> bool:
    """Return True if all non-empty path segments of ``needle`` appear in order in ``haystack``."""
    n_segs = [s for s in needle.strip("/").split("/") if s]
    h_segs = [s for s in haystack.strip("/").split("/") if s]
    if len(n_segs) < 2 or len(n_segs) > len(h_segs):
        return False
    it = iter(h_segs)
    return all(any(h == n for h in it) for n in n_segs)


def _collect_route_candidates(
    graph: BlastGraph,
    req_method: str | None,
    req_path: str,
    rel_filepath: str | None,
) -> list[dict[str, Any]]:
    """Collect matching server HTTP routes with exact, suffix, /api/, and segment fallback."""
    paths_to_try = [req_path]
    if req_path.startswith("/api/"):
        paths_to_try.append(req_path[4:] or "/")

    for idx, probe in enumerate(paths_to_try):
        seen_routes: set[tuple[str, int, str]] = set()
        exact_matches: list[dict[str, Any]] = []
        suffix_matches: list[dict[str, Any]] = []
        subseq_matches: list[dict[str, Any]] = []
        for norm_path, ep_items in sorted(graph._endpoints_by_norm_path.items()):
            for ep, _is_param in ep_items:
                if ep.role != "server" or ep.protocol != "http":
                    continue
                if rel_filepath is not None and ep.file != rel_filepath:
                    continue
                if req_method is not None and ep.method.upper() != req_method:
                    continue
                ep_norm = _norm_route_for_lookup(ep.path)
                is_exact = ep_norm == probe or norm_path == probe
                is_suffix = (
                    ep_norm.endswith(probe)
                    or probe.endswith(ep_norm)
                    or norm_path.endswith(probe)
                )
                is_subseq = idx > 0 and _is_segment_subsequence(probe, ep_norm)
                if not is_exact and not is_suffix and not is_subseq:
                    continue
                key = (ep.file, int(ep.line), ep.symbol)
                if key in seen_routes:
                    continue
                seen_routes.add(key)
                cand = {
                    "file": ep.file,
                    "line_start": int(ep.line),
                    "line_end": int(ep.line),
                    "qualified_name": ep.symbol or f"{ep.method.upper()} {ep.path}",
                    "kind": f"route:{ep.method.upper()} {ep.path}",
                    "_method": ep.method.upper(),
                    "_path": ep.path,
                }
                if is_exact:
                    exact_matches.append(cand)
                elif is_suffix:
                    suffix_matches.append(cand)
                else:
                    subseq_matches.append(cand)
        cands = exact_matches or suffix_matches or subseq_matches
        if cands:
            cands.sort(key=lambda c: (c["file"], c["line_start"], c["qualified_name"]))
            return cands
    return []


def resolve_blast_target(
    graph: BlastGraph,
    repo_root: Path,
    *,
    filepath: str | None = None,
    modified_lines: int | list[int] | str | None = None,
    symbol: str | None = None,
) -> dict[str, Any]:
    """Resolve ``(filepath, modified_lines, symbol)`` into exact file + lines or disambiguation."""
    rel_filepath: str | None = None
    if filepath is not None and filepath.strip():
        rel_filepath = normalize_rel_filepath(filepath, repo_root)

    sym_clean = symbol.strip() if isinstance(symbol, str) and symbol.strip() else None

    if isinstance(modified_lines, str) and not modified_lines.strip():
        modified_lines = None
    if rel_filepath is not None and modified_lines is not None:
        return {
            "ok": True,
            "filepath": rel_filepath,
            "lines": parse_modified_lines(modified_lines),
            "resolved_symbol": sym_clean,
        }
    if rel_filepath is not None and sym_clean is None:
        return {
            "ok": False,
            "ambiguous": False,
            "error": "modified_lines or symbol is required when filepath is provided",
            "symbol": None,
        }
    if rel_filepath is None and modified_lines is not None and sym_clean is None:
        return {
            "ok": False,
            "ambiguous": False,
            "error": "filepath is required when modified_lines is provided without symbol",
            "symbol": None,
        }
    if sym_clean is None:
        return {
            "ok": False,
            "ambiguous": False,
            "error": "filepath and modified_lines (or symbol) are required",
            "symbol": None,
        }

    route_m = _HTTP_ROUTE_PREFIX_RE.match(sym_clean)
    if route_m is not None:
        req_method = route_m.group(1).upper() if route_m.group(1) else None
        req_path = _norm_route_for_lookup(route_m.group(2))
        route_cands = _collect_route_candidates(graph, req_method, req_path, rel_filepath)
        if len(route_cands) == 1:
            hit = route_cands[0]
            return {
                "ok": True,
                "filepath": hit["file"],
                "lines": [hit["line_start"]],
                "resolved_symbol": hit["qualified_name"],
                "resolved_route": {"method": hit["_method"], "path": hit["_path"]},
            }
        if len(route_cands) > 1:
            public_cands = [
                {k: v for k, v in c.items() if not k.startswith("_")}
                for c in route_cands[:15]
            ]
            first_kind = str(public_cands[0].get("kind", "")).removeprefix("route:")
            return {
                "ok": False,
                "ambiguous": True,
                "symbol": sym_clean,
                "candidates": public_cands,
                "hint": f"Multiple routes match; pass an exact route such as {first_kind!r}.",
            }
        return {
            "ok": False,
            "ambiguous": False,
            "error": f"HTTP route not found: {sym_clean}",
            "symbol": sym_clean,
        }

    defs = graph.find_definitions(sym_clean)
    if rel_filepath is not None:
        defs = [d for d in defs if d.file == rel_filepath]
    if not defs and "." in sym_clean:
        mod_prefix = sym_clean.rsplit(".", 1)[0]
        mod_suffix = mod_prefix.replace(".", "/") + ".py"
        mod_routes: list[dict[str, Any]] = []
        seen_mod_r: set[tuple[str, int, str]] = set()
        for _np, ep_items in sorted(graph._endpoints_by_norm_path.items()):
            for ep, _ in ep_items:
                if ep.role != "server" or ep.protocol != "http":
                    continue
                if not (ep.symbol.startswith(mod_prefix + ".") or ep.file.endswith(mod_suffix)):
                    continue
                rk = (ep.file, int(ep.line), ep.symbol)
                if rk in seen_mod_r:
                    continue
                seen_mod_r.add(rk)
                mod_routes.append({
                    "file": ep.file,
                    "line_start": int(ep.line),
                    "line_end": int(ep.line),
                    "qualified_name": ep.symbol or f"{ep.method.upper()} {ep.path}",
                    "kind": f"route:{ep.method.upper()} {ep.path}",
                    "_method": ep.method.upper(),
                    "_path": ep.path,
                })
        if len(mod_routes) == 1:
            hit = mod_routes[0]
            return {
                "ok": True,
                "filepath": hit["file"],
                "lines": [hit["line_start"]],
                "resolved_symbol": hit["qualified_name"],
                "resolved_route": {"method": hit["_method"], "path": hit["_path"]},
            }
        if len(mod_routes) > 1:
            mod_routes.sort(key=lambda c: (c["file"], c["line_start"], c["qualified_name"]))
            pub = [{k: v for k, v in c.items() if not k.startswith("_")} for c in mod_routes[:15]]
            first_kind = str(pub[0].get("kind", "")).removeprefix("route:")
            return {
                "ok": False,
                "ambiguous": True,
                "symbol": sym_clean,
                "candidates": pub,
                "hint": f"Multiple routes on module; pass an exact route such as {first_kind!r}.",
            }
    if not defs:
        return {
            "ok": False,
            "ambiguous": False,
            "error": f"Symbol not found: {sym_clean}",
            "symbol": sym_clean,
        }
    defs_sorted = sorted(defs, key=lambda d: (d.file, d.line_start, d.name))
    if len(defs_sorted) == 1:
        d = defs_sorted[0]
        ls = max(1, int(d.line_start))
        le = max(ls, int(d.line_end))
        return {
            "ok": True,
            "filepath": d.file,
            "lines": list(range(ls, le + 1)),
            "resolved_symbol": d.name,
        }
    cands = [
        {
            "file": d.file,
            "line_start": int(d.line_start),
            "line_end": int(d.line_end),
            "qualified_name": d.name,
            "kind": d.kind,
        }
        for d in defs_sorted[:15]
    ]
    return {
        "ok": False,
        "ambiguous": True,
        "symbol": sym_clean,
        "candidates": cands,
    }
