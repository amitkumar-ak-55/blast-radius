"""MCP server exposing BlastRadius tools over stdio."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

try:
    from mcp.server.mcpserver import Context, MCPServer
    from mcp.types import ClientCapabilities, RootsCapability, ToolAnnotations
except ImportError:  # pragma: no cover — compatibility with mcp v1.x
    from mcp.server.fastmcp import Context, FastMCP as MCPServer  # type: ignore[attr-defined,no-redef,unused-ignore]

    try:
        from mcp.types import ClientCapabilities, RootsCapability, ToolAnnotations
    except ImportError:
        ClientCapabilities = None  # type: ignore[assignment,misc]
        RootsCapability = None  # type: ignore[assignment,misc]
        ToolAnnotations = None  # type: ignore[assignment,misc]

from blastradius.blast import (
    DEFAULT_CAP,
    canonicalize_dict,
    compute_blast_radius,
    get_symbol_callers_result,
    get_type_definition_result,
    normalize_rel_filepath,
    normalize_scope,
    parse_modified_lines,
)
from blastradius.cache import (
    build_cache_entry,
    compute_file_hash,
    deserialize_file_facts,
    get_stale_files,
    load_cache,
    save_cache,
)
from blastradius.graph import BlastGraph, build_graph
from blastradius.indexer import FileFacts, iter_source_files, parse_file, posix_rel
from blastradius.resolver import resolve_references
from blastradius.risk import assess_change_risk_result, get_hidden_contracts_result
from blastradius.trace_error import trace_error_result
from blastradius.verify import get_calibration_status_result, verify_edit_impact_result
from blastradius.architecture import get_architecture_view_result

logger = logging.getLogger("blastradius")
mcp = MCPServer("BlastRadius")
_READ_ONLY_TOOL = (
    ToolAnnotations.model_validate(
        {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    if ToolAnnotations is not None
    else None
)
_CALIBRATION_WRITE_TOOL = (
    ToolAnnotations.model_validate(
        {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        }
    )
    if ToolAnnotations is not None
    else None
)

# In-memory cache keyed by resolved repo_root string.
_graph_cache: dict[str, tuple[BlastGraph, dict[str, FileFacts], dict[str, str]]] = {}


def _configure_logging() -> None:
    """Configure logging to stderr only so stdout stays reserved for MCP JSON-RPC."""
    logging.basicConfig(
        level=logging.WARNING,
        stream=sys.stderr,
        format="[blastradius] %(levelname)s: %(message)s",
        force=True,
    )


def _file_uri_to_path(uri: str) -> Path | None:
    """Convert a file:// URI to a local Path across Windows and POSIX."""
    parsed = urlparse(str(uri))
    if parsed.scheme != "file":
        return None
    raw_path = unquote(parsed.path)
    # Strip leading slash before Windows drive letters like /D:/repo
    if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
        raw_path = raw_path[1:]
    if parsed.netloc and parsed.netloc not in ("", "localhost"):
        raw_path = f"//{parsed.netloc}{raw_path}"
    return Path(raw_path)


def _find_repo_marker(start: Path) -> Path | None:
    """Walk upward from start looking for .git or pyproject.toml."""
    cur = start.resolve()
    if cur.is_file():
        cur = cur.parent
    while True:
        if (cur / ".git").exists() or (cur / "pyproject.toml").exists():
            return cur
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent


def resolve_repo_root(
    repo_path: str | None = None,
    *,
    mcp_roots: list[Path] | None = None,
    hint_filepath: str | None = None,
) -> Path:
    """Resolve repository root in strict priority order.

    1. Explicit ``repo_path`` argument
    2. MCP client roots or ``BLASTRADIUS_REPO_ROOT`` environment variable
    3. Nearest parent containing ``.git`` or ``pyproject.toml`` (from cwd, then hint)
    """
    if repo_path is not None:
        cleaned = repo_path.strip()
        if not cleaned:
            raise ValueError("repo_path must not be empty")
        p = Path(cleaned).expanduser().resolve()
        if p.is_dir():
            return p
        raise ValueError(f"repo_path is not a directory: {repo_path}")

    if mcp_roots:
        for root in mcp_roots:
            resolved = root.resolve()
            if resolved.is_dir():
                return resolved

    env_root = os.environ.get("BLASTRADIUS_REPO_ROOT")
    if env_root:
        p = Path(env_root).expanduser().resolve()
        if p.is_dir():
            return p
        print(
            f"[blastradius] warning: BLASTRADIUS_REPO_ROOT={env_root} is not a directory",
            file=sys.stderr,
        )

    found = _find_repo_marker(Path.cwd())
    if found is not None:
        return found

    if hint_filepath:
        hint = Path(hint_filepath.strip().replace("\\", "/"))
        if hint.is_absolute():
            found = _find_repo_marker(hint)
            if found is not None:
                return found

    raise ValueError(
        "Cannot determine repo root. Pass repo_path, set BLASTRADIUS_REPO_ROOT, "
        "or run from within a repository."
    )


async def _extract_mcp_roots(ctx: Any | None) -> list[Path]:
    """Query MCP client roots if the client declared roots capability."""
    if ctx is None:
        return []
    try:
        session = ctx.session
        if (
            ClientCapabilities is not None
            and RootsCapability is not None
            and hasattr(session, "check_client_capability")
            and not session.check_client_capability(
                ClientCapabilities(roots=RootsCapability())
            )
        ):
            return []
        result = await session.list_roots()
    except Exception as exc:
        logger.debug("MCP session list_roots unavailable: %s", exc)
        return []

    paths: list[Path] = []
    for root in getattr(result, "roots", []) or []:
        p = _file_uri_to_path(str(getattr(root, "uri", "")))
        if p is not None and p.is_dir():
            paths.append(p)
    return paths


def _collect_current_hashes(repo_root: Path) -> tuple[dict[str, str], dict[str, Path]]:
    """Return ({posix_rel: sha256}, {posix_rel: Path}) for all indexable source files."""
    hashes: dict[str, str] = {}
    paths: dict[str, Path] = {}
    for fpath in iter_source_files(repo_root):
        rel = posix_rel(fpath, repo_root)
        try:
            hashes[rel] = compute_file_hash(fpath)
            paths[rel] = fpath
        except OSError as exc:
            print(f"[blastradius] warning: cannot hash {rel}: {exc}", file=sys.stderr)
    return hashes, paths


def ensure_graph(repo_root: Path) -> tuple[BlastGraph, list[str]]:
    """Return a fresh BlastGraph and any deterministic indexing warnings."""
    repo_root = repo_root.resolve()
    root_key = str(repo_root)

    current_hashes, path_map = _collect_current_hashes(repo_root)

    if root_key in _graph_cache:
        mem_graph, mem_facts, mem_hashes = _graph_cache[root_key]
        changed, deleted = get_stale_files(mem_hashes, current_hashes)
        if not changed and not deleted:
            return mem_graph, _collect_warnings(mem_facts)
        base_facts = dict(mem_facts)
        disk_entries: dict[str, Any] = {
            p: build_cache_entry(mem_hashes[p], f) for p, f in mem_facts.items() if p in mem_hashes
        }
    else:
        disk_entries = load_cache(repo_root)
        cached_hashes = {
            p: entry["hash"]
            for p, entry in disk_entries.items()
            if isinstance(entry, dict) and isinstance(entry.get("hash"), str)
        }
        changed, deleted = get_stale_files(cached_hashes, current_hashes)
        base_facts = {}

    file_facts: dict[str, FileFacts] = {}
    new_cache_entries: dict[str, Any] = {}

    for posix_path, file_hash in current_hashes.items():
        if posix_path in changed:
            continue
        if posix_path in base_facts:
            file_facts[posix_path] = base_facts[posix_path]
            new_cache_entries[posix_path] = disk_entries.get(
                posix_path, build_cache_entry(file_hash, base_facts[posix_path])
            )
            continue
        entry = disk_entries.get(posix_path)
        if isinstance(entry, dict) and "facts" in entry:
            try:
                facts = deserialize_file_facts(entry["facts"])
                file_facts[posix_path] = facts
                new_cache_entries[posix_path] = entry
                continue
            except (KeyError, TypeError, ValueError) as exc:
                print(
                    f"[blastradius] warning: invalid cached facts for {posix_path}, "
                    f"re-indexing: {exc}",
                    file=sys.stderr,
                )
        changed.add(posix_path)

    if changed:
        print(f"[blastradius] indexing {len(changed)} file(s)...", file=sys.stderr)
        for posix_path in sorted(changed):
            fpath = path_map.get(posix_path)
            if fpath is None:
                continue
            facts = parse_file(fpath, repo_root)
            file_facts[posix_path] = facts
            new_cache_entries[posix_path] = build_cache_entry(
                current_hashes[posix_path], facts
            )

    warnings = _collect_warnings(file_facts)
    if not save_cache(repo_root, new_cache_entries):
        warnings.append("cache write failed; running with in-memory index")

    resolution = resolve_references(file_facts, repo_root)
    graph = build_graph(resolution, file_facts)
    _graph_cache[root_key] = (graph, file_facts, current_hashes)
    return graph, warnings


def _collect_warnings(file_facts: dict[str, FileFacts]) -> list[str]:
    """Collect all file-level indexing warnings deterministically."""
    warnings: list[str] = []
    for posix_path in sorted(file_facts):
        warnings.extend(file_facts[posix_path].warnings)
    return warnings


def run_get_symbol_callers(
    symbol_name: str,
    scope: str = "repo",
    repo_path: str | None = None,
    cap: int = DEFAULT_CAP,
    mcp_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Synchronous implementation of ``get_symbol_callers``."""
    try:
        repo_root = resolve_repo_root(repo_path, mcp_roots=mcp_roots)
        if not symbol_name or not symbol_name.strip():
            raise ValueError("symbol_name must not be empty")
        norm_scope = normalize_scope(scope, repo_root)
        graph, warnings = ensure_graph(repo_root)
        result = get_symbol_callers_result(
            symbol_name, graph, scope=norm_scope, cap=cap, repo_root=repo_root
        )
    except (ValueError, OSError) as exc:
        return canonicalize_dict({
            "ambiguous": False,
            "callers": [],
            "definitions": [],
            "error": str(exc),
            "grouped_callers": {},
            "symbol": symbol_name,
            "total_callers": 0,
            "truncated": False,
        })
    if warnings:
        result["warnings"] = warnings
    return canonicalize_dict(result)


def run_get_blast_radius(
    filepath: str,
    modified_lines: int | list[int] | str,
    repo_path: str | None = None,
    cap: int = DEFAULT_CAP,
    mcp_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Synchronous implementation of ``get_blast_radius``."""
    try:
        repo_root = resolve_repo_root(
            repo_path, mcp_roots=mcp_roots, hint_filepath=filepath
        )
        rel_filepath = normalize_rel_filepath(filepath, repo_root)
        parsed_lines = parse_modified_lines(modified_lines)
        graph, warnings = ensure_graph(repo_root)
        result = compute_blast_radius(
            rel_filepath, parsed_lines, graph, cap=cap, repo_root=repo_root
        )
    except (ValueError, OSError) as exc:
        return canonicalize_dict({
            "affected": [],
            "error": str(exc),
            "source_definitions": [],
            "test_files": [],
            "total_affected": 0,
            "truncated": False,
        })
    if warnings:
        result["warnings"] = warnings
    return canonicalize_dict(result)


def run_get_type_definition(
    symbol: str,
    repo_path: str | None = None,
    cap: int = DEFAULT_CAP,
    mcp_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Synchronous implementation of ``get_type_definition``."""
    try:
        repo_root = resolve_repo_root(repo_path, mcp_roots=mcp_roots)
        if not symbol or not symbol.strip():
            raise ValueError("symbol must not be empty")
        graph, warnings = ensure_graph(repo_root)
        result = get_type_definition_result(symbol, graph, cap=cap)
    except (ValueError, OSError) as exc:
        return canonicalize_dict({
            "definitions": [],
            "error": str(exc),
            "symbol": symbol,
            "truncated": False,
        })
    if warnings:
        result["warnings"] = warnings
    return canonicalize_dict(result)


def run_trace_error(
    traceback_text: str,
    repo_path: str | None = None,
    cap: int = DEFAULT_CAP,
    mcp_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Synchronous implementation of ``trace_error``."""
    try:
        repo_root = resolve_repo_root(repo_path, mcp_roots=mcp_roots)
        graph, graph_warnings = ensure_graph(repo_root)
        result = trace_error_result(traceback_text, graph, repo_root=repo_root, cap=cap)
    except (ValueError, OSError) as exc:
        return canonicalize_dict({
            "callers": [],
            "error": str(exc),
            "external_frames": 0,
            "frames": [],
            "in_repo_frames": 0,
            "test_files": [],
            "total_callers": 0,
            "total_frames": 0,
            "truncated": False,
        })
    merged_warnings = list(graph_warnings) + list(result.get("warnings", []))
    if merged_warnings:
        result["warnings"] = merged_warnings
    return canonicalize_dict(result)


def run_get_architecture_view(
    view: str = "summary",
    scope: str = "repo",
    repo_path: str | None = None,
    layer_rules: dict[str, Any] | None = None,
    cap: int = DEFAULT_CAP,
    mcp_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Synchronous implementation of ``get_architecture_view``."""
    try:
        repo_root = resolve_repo_root(repo_path, mcp_roots=mcp_roots)
        graph, warnings = ensure_graph(repo_root)
        result = get_architecture_view_result(
            graph,
            view=view,
            scope=scope,
            repo_root=repo_root,
            cap=cap,
            layer_rules=layer_rules,
        )
    except (ValueError, OSError) as exc:
        return canonicalize_dict({
            "error": str(exc),
            "items": [],
            "scope": scope or "repo",
            "total": 0,
            "truncated": False,
            "view": (view or "summary").strip().lower(),
        })
    if warnings:
        result["warnings"] = warnings
    return canonicalize_dict(result)


def run_assess_change_risk(
    filepath: str,
    modified_lines: int | list[int] | str,
    repo_path: str | None = None,
    cap: int = DEFAULT_CAP,
    mcp_roots: list[Path] | None = None,
    calibrated: bool = False,
) -> dict[str, Any]:
    """Synchronous implementation of ``assess_change_risk``."""
    try:
        repo_root = resolve_repo_root(
            repo_path, mcp_roots=mcp_roots, hint_filepath=filepath
        )
        rel_filepath = normalize_rel_filepath(filepath, repo_root)
        parsed_lines = parse_modified_lines(modified_lines)
        graph, graph_warnings = ensure_graph(repo_root)
        result = assess_change_risk_result(
            rel_filepath,
            parsed_lines,
            graph,
            cap=cap,
            repo_root=repo_root,
            calibrated=calibrated,
        )
    except (ValueError, OSError) as exc:
        return canonicalize_dict({
            "affected": [],
            "calibrated": False,
            "error": str(exc),
            "factors": [],
            "hidden_contracts": [],
            "risk_level": "low",
            "risk_score": 0,
            "source_definitions": [],
            "test_files": [],
            "total_affected": 0,
            "total_contracts": 0,
            "truncated": False,
        })
    merged_warnings = list(graph_warnings) + list(result.get("warnings", []))
    if merged_warnings:
        result["warnings"] = merged_warnings
    return canonicalize_dict(result)


def run_verify_edit_impact(
    filepath: str | None = None,
    modified_lines: int | list[int] | str | None = None,
    diff_text: str | None = None,
    test_output: str = "",
    failed_tests: list[str] | None = None,
    passed_tests: list[str] | None = None,
    record_calibration: bool = False,
    repo_path: str | None = None,
    cap: int = DEFAULT_CAP,
    mcp_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Synchronous implementation of ``verify_edit_impact``."""
    try:
        repo_root = resolve_repo_root(
            repo_path, mcp_roots=mcp_roots, hint_filepath=filepath
        )
        graph, graph_warnings = ensure_graph(repo_root)
        result = verify_edit_impact_result(
            graph=graph,
            repo_root=repo_root,
            filepath=filepath,
            modified_lines=modified_lines,
            diff_text=diff_text,
            test_output=test_output,
            failed_tests=failed_tests,
            passed_tests=passed_tests,
            record_calibration=record_calibration,
            cap=cap,
        )
    except (ValueError, OSError) as exc:
        return canonicalize_dict({
            "actual_changed_files": [],
            "actual_failed_files": [],
            "calibration_recorded": False,
            "error": str(exc),
            "file_precision": None,
            "file_recall": None,
            "hit_files": [],
            "missed_diagnostics": [],
            "missed_files": [],
            "missed_test_files": [],
            "passed_predicted_tests": [],
            "predicted_test_hits": [],
            "runner": "unknown",
            "target_files": [],
            "test_recall": None,
            "truncated": False,
            "unmodified_predicted_files": [],
        })
    merged_warnings = list(graph_warnings) + list(result.get("warnings", []))
    if merged_warnings:
        result["warnings"] = merged_warnings
    return canonicalize_dict(result)


def run_get_calibration_status(
    repo_path: str | None = None,
    mcp_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Synchronous implementation of ``get_calibration_status``."""
    try:
        repo_root = resolve_repo_root(repo_path, mcp_roots=mcp_roots)
        result = get_calibration_status_result(repo_root)
    except (ValueError, OSError) as exc:
        return canonicalize_dict({
            "active": False,
            "calibrated_weights": {},
            "confidence_stats": {},
            "default_weights": {},
            "error": str(exc),
            "factor_stats": {},
            "min_runs_required": 5,
            "runs_count": 0,
            "truncated": False,
        })
    return canonicalize_dict(result)


def run_get_hidden_contracts(
    filepath: str | None = None,
    scope: str = "repo",
    repo_path: str | None = None,
    cap: int = DEFAULT_CAP,
    mcp_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Synchronous implementation of ``get_hidden_contracts``."""
    try:
        repo_root = resolve_repo_root(
            repo_path, mcp_roots=mcp_roots, hint_filepath=filepath
        )
        graph, warnings = ensure_graph(repo_root)
        result = get_hidden_contracts_result(
            graph,
            filepath=filepath,
            scope=scope,
            repo_root=repo_root,
            cap=cap,
        )
    except (ValueError, OSError) as exc:
        return canonicalize_dict({
            "contracts": [],
            "error": str(exc),
            "scope": scope or "repo",
            "total_contracts": 0,
            "truncated": False,
        })
    if warnings:
        result["warnings"] = warnings
    return canonicalize_dict(result)


@mcp.tool(annotations=_READ_ONLY_TOOL)
async def get_symbol_callers(
    symbol_name: str,
    scope: str = "repo",
    repo_path: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Return every static call site for a symbol across the repository."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_get_symbol_callers(
        symbol_name=symbol_name,
        scope=scope,
        repo_path=repo_path,
        mcp_roots=roots,
    )


@mcp.tool(annotations=_READ_ONLY_TOOL)
async def get_blast_radius(
    filepath: str,
    modified_lines: int | list[int] | str,
    repo_path: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Map planned or modified lines to downstream files, affected functions, and tests."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_get_blast_radius(
        filepath=filepath,
        modified_lines=modified_lines,
        repo_path=repo_path,
        mcp_roots=roots,
    )


@mcp.tool(annotations=_READ_ONLY_TOOL)
async def get_type_definition(
    symbol: str,
    repo_path: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Return signature, first docstring line, decorators, and annotations without the body."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_get_type_definition(
        symbol=symbol,
        repo_path=repo_path,
        mcp_roots=roots,
    )


@mcp.tool(annotations=_READ_ONLY_TOOL)
async def trace_error(
    traceback_text: str,
    repo_path: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Map a pasted stack trace to in-repo definitions, direct callers, and tests."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_trace_error(
        traceback_text=traceback_text,
        repo_path=repo_path,
        mcp_roots=roots,
    )


@mcp.tool(annotations=_READ_ONLY_TOOL)
async def get_architecture_view(
    view: str = "summary",
    scope: str = "repo",
    repo_path: str | None = None,
    layer_rules: dict[str, Any] | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Return read-only architecture views derived from the dependency graph."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_get_architecture_view(
        view=view,
        scope=scope,
        repo_path=repo_path,
        layer_rules=layer_rules,
        mcp_roots=roots,
    )


@mcp.tool(annotations=_READ_ONLY_TOOL)
async def assess_change_risk(
    filepath: str,
    modified_lines: int | list[int] | str,
    repo_path: str | None = None,
    calibrated: bool = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Score change risk (0-100) with explainable factors and hidden contracts."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_assess_change_risk(
        filepath=filepath,
        modified_lines=modified_lines,
        repo_path=repo_path,
        mcp_roots=roots,
        calibrated=calibrated,
    )


@mcp.tool(annotations=_READ_ONLY_TOOL)
async def get_hidden_contracts(
    filepath: str | None = None,
    scope: str = "repo",
    repo_path: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Return shared env keys, mutable module globals, and HTTP/RPC contracts."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_get_hidden_contracts(
        filepath=filepath,
        scope=scope,
        repo_path=repo_path,
        mcp_roots=roots,
    )


@mcp.tool(annotations=_CALIBRATION_WRITE_TOOL)
async def verify_edit_impact(
    filepath: str | None = None,
    modified_lines: int | list[int] | str | None = None,
    diff_text: str | None = None,
    test_output: str = "",
    failed_tests: list[str] | None = None,
    passed_tests: list[str] | None = None,
    record_calibration: bool = False,
    repo_path: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Verify pre-edit predictions against diff and test output, optionally calibrating weights."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_verify_edit_impact(
        filepath=filepath,
        modified_lines=modified_lines,
        diff_text=diff_text,
        test_output=test_output,
        failed_tests=failed_tests,
        passed_tests=passed_tests,
        record_calibration=record_calibration,
        repo_path=repo_path,
        mcp_roots=roots,
    )


@mcp.tool(annotations=_READ_ONLY_TOOL)
async def get_calibration_status(
    repo_path: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Return observed breakage calibration stats and adjusted factor weights."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_get_calibration_status(
        repo_path=repo_path,
        mcp_roots=roots,
    )


def main() -> None:
    """Console entry point for the BlastRadius MCP server over stdio."""
    _configure_logging()
    mcp.run()


if __name__ == "__main__":
    main()
