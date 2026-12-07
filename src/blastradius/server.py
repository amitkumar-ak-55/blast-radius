"""MCP server exposing BlastRadius tools over stdio."""

from __future__ import annotations

import inspect
import json
import logging
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal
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
    DEFAULT_MAX_TOKENS,
    _compute_blast_radius_full,
    canonicalize_dict,
    compute_blast_radius,
    get_symbol_callers_result,
    get_symbol_context_result,
    get_type_definition_result,
    normalize_rel_filepath,
    normalize_scope,
    parse_modified_lines,
)
from blastradius.cache import (
    build_cache_entry,
    compute_file_hash,
    contained_cache_path,
    deserialize_file_facts,
    get_stale_files,
    load_cache,
    record_pre_edit_snapshot,
    save_cache,
)
from blastradius.config_io import read_contained_config_bytes
from blastradius.coverage_map import merge_runtime_coverage_tests
from blastradius.git_cochange import get_cochange_suggestions
from blastradius.graph import BlastGraph, build_graph
from blastradius.indexer import (
    MAX_FILE_BYTES,
    FileFacts,
    SKIP_DIRS,
    iter_source_files,
    parse_file,
    posix_rel,
)
from blastradius.resolver import iter_ts_config_files, resolve_references
from blastradius.response_budget import enforce_response_budget
from blastradius.risk import (
    assess_change_risk_result,
    get_hidden_contracts_result,
    score_prediction,
    validate_risk_target,
)
from blastradius.trace_error import trace_error_result
from blastradius.verify import get_calibration_status_result, verify_edit_impact_result
from blastradius.architecture import get_architecture_view_result
from blastradius.compact_format import (
    project_blast_radius_compact,
    project_symbol_context_compact,
    project_verify_compact,
)

logger = logging.getLogger("blastradius")
VALID_PROFILES: tuple[str, ...] = ("full", "core")
VALID_OUTPUT_PROFILES: tuple[str, ...] = ("full", "compact")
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
# Value: (graph, file facts, source hashes, tsconfig/jsconfig hashes).
_graph_cache: dict[
    str, tuple[BlastGraph, dict[str, FileFacts], dict[str, str], dict[str, str]]
] = {}
_stale_files_cache: dict[str, list[dict[str, str]]] = {}
_disk_entries_cache: dict[str, dict[str, Any]] = {}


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


def _hash_indexable_file(fpath: Path) -> str:
    """Hash a file without reading oversized files; track their size instead."""
    size = fpath.stat().st_size
    if size > MAX_FILE_BYTES:
        return f"oversized:{size}"
    return compute_file_hash(fpath)


def _collect_current_hashes(repo_root: Path) -> tuple[dict[str, str], dict[str, Path]]:
    """Return ({posix_rel: sha256}, {posix_rel: Path}) for all indexable source files."""
    hashes: dict[str, str] = {}
    paths: dict[str, Path] = {}
    for fpath in iter_source_files(repo_root):
        rel = posix_rel(fpath, repo_root)
        try:
            hashes[rel] = _hash_indexable_file(fpath)
            paths[rel] = fpath
        except OSError as exc:
            print(f"[blastradius] warning: cannot hash {rel}: {exc}", file=sys.stderr)
    return hashes, paths


def _collect_config_hashes(repo_root: Path) -> dict[str, str]:
    """Return deterministic SHA-256 hashes for repo-contained TS/JS config files
    plus the ownership / root / TS config files that drive resolution.

    Editing only one of these files (without touching source) must invalidate
    and rebuild the graph, so they all participate in the freshness fingerprint.
    """
    hashes: dict[str, str] = {}
    repo_root = repo_root.resolve()

    def _hash_file(p: Path) -> None:
        data, reason = read_contained_config_bytes(repo_root, p)
        if reason is not None or data is None:
            return
        try:
            rel = p.relative_to(repo_root).as_posix()
        except ValueError:
            return
        try:
            hashes[rel] = _hash_indexable_file(p)
        except OSError as exc:
            print(f"[blastradius] warning: cannot hash {rel}: {exc}", file=sys.stderr)

    for cfg_path in iter_ts_config_files(repo_root):
        _hash_file(cfg_path)

    # pyproject.toml drives pytest pythonpath (Python execution roots).
    _hash_file(repo_root / "pyproject.toml")
    # Dockerfile launch roots corroborate service ownership.
    _hash_file(repo_root / "Dockerfile")
    for sub in sorted(p for p in repo_root.iterdir() if p.is_dir() and p.name not in SKIP_DIRS):
        _hash_file(sub / "Dockerfile")

    # vite.config.* / next.config.* at repo root (copies inside the source tree
    # are hashed via current_hashes; these catch repo-root and app-root copies).
    for pattern in ("vite.config.", "next.config."):
        for p in sorted(p for p in repo_root.iterdir() if p.is_file()):
            if p.name.startswith(pattern):
                _hash_file(p)

    return hashes


def _stale_error_message(facts: FileFacts, posix_path: str) -> str:
    """Return a concise diagnostic message for a parse_error_stale FileFacts."""
    return facts.parse_error or (
        facts.warnings[0] if facts.warnings else f"syntax error in {posix_path}"
    )


def _prior_valid_facts(
    posix_path: str,
    base_facts: dict[str, FileFacts],
    disk_entries: dict[str, Any],
    prior_hashes: dict[str, str],
) -> tuple[FileFacts | None, str | None]:
    """Return prior valid LKG FileFacts and hash for posix_path if available."""
    prior_hash = prior_hashes.get(posix_path)
    if posix_path in base_facts:
        pf = base_facts[posix_path]
        if pf.parse_status == "ok" and prior_hash:
            return pf, prior_hash
    entry = disk_entries.get(posix_path)
    if isinstance(entry, dict) and "facts" in entry and isinstance(entry.get("hash"), str):
        try:
            pf = deserialize_file_facts(entry["facts"])
            if pf.parse_status == "ok":
                return pf, str(entry["hash"])
        except (KeyError, TypeError, ValueError):
            return None, None
    return None, None


def ensure_graph_state(
    repo_root: Path,
) -> tuple[BlastGraph, list[str], list[dict[str, str]]]:
    """Return (BlastGraph, warnings, stale_files) preserving LKG facts on syntax errors."""
    repo_root = repo_root.resolve()
    contained_cache_path(repo_root)
    root_key = str(repo_root)

    current_hashes, path_map = _collect_current_hashes(repo_root)
    current_config_hashes = _collect_config_hashes(repo_root)

    if root_key in _graph_cache:
        mem_graph, mem_facts, mem_hashes, mem_config_hashes = _graph_cache[root_key]
        changed, deleted = get_stale_files(mem_hashes, current_hashes)
        config_changed = mem_config_hashes != current_config_hashes
        if not changed and not deleted and not config_changed:
            return (
                mem_graph,
                _collect_warnings(mem_facts) + list(mem_graph.warnings),
                list(_stale_files_cache.get(root_key, [])),
            )
        if not changed and not deleted:
            # Config-only change: facts are unchanged, so only re-resolve and rebuild.
            resolution = resolve_references(mem_facts, repo_root)
            graph = build_graph(resolution, mem_facts, repo_root=repo_root)
            _graph_cache[root_key] = (
                graph,
                mem_facts,
                dict(mem_hashes),
                current_config_hashes,
            )
            warnings = _collect_warnings(mem_facts) + list(graph.warnings)
            return graph, warnings, list(_stale_files_cache.get(root_key, []))
        base_facts = dict(mem_facts)
        prior_hashes = dict(mem_hashes)
        disk_entries = _disk_entries_cache.get(root_key, {})
    else:
        disk_entries = load_cache(repo_root)
        prior_hashes = {
            p: entry["hash"]
            for p, entry in disk_entries.items()
            if isinstance(entry, dict) and isinstance(entry.get("hash"), str)
        }
        changed, deleted = get_stale_files(prior_hashes, current_hashes)
        base_facts = {}

    file_facts: dict[str, FileFacts] = {}
    effective_hashes: dict[str, str] = {}
    new_cache_entries: dict[str, Any] = {}
    stale_files: list[dict[str, str]] = []
    lkg_warnings: list[str] = []

    for posix_path, file_hash in current_hashes.items():
        if posix_path in changed:
            continue
        if posix_path in base_facts:
            facts = base_facts[posix_path]
            file_facts[posix_path] = facts
            effective_hashes[posix_path] = prior_hashes.get(posix_path, file_hash)
            if facts.parse_status == "parse_error_stale":
                stale_files.append(
                    {"error": _stale_error_message(facts, posix_path), "file": posix_path}
                )
            cached_entry = disk_entries.get(posix_path)
            if cached_entry is None:
                cached_entry = build_cache_entry(effective_hashes[posix_path], facts)
            new_cache_entries[posix_path] = cached_entry
            continue
        entry = disk_entries.get(posix_path)
        if isinstance(entry, dict) and "facts" in entry:
            try:
                facts = deserialize_file_facts(entry["facts"])
                file_facts[posix_path] = facts
                effective_hashes[posix_path] = prior_hashes.get(posix_path, file_hash)
                if facts.parse_status == "parse_error_stale":
                    stale_files.append(
                        {"error": _stale_error_message(facts, posix_path), "file": posix_path}
                    )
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
            if facts.parse_status == "parse_error_stale":
                prior_facts, prior_hash = _prior_valid_facts(
                    posix_path, base_facts, disk_entries, prior_hashes
                )
                err_msg = _stale_error_message(facts, posix_path)
                if prior_facts is not None and prior_hash is not None:
                    file_facts[posix_path] = prior_facts
                    effective_hashes[posix_path] = prior_hash
                    new_cache_entries[posix_path] = build_cache_entry(prior_hash, prior_facts)
                    stale_files.append({"error": err_msg, "file": posix_path})
                    lkg_warnings.append(
                        f"LKG cache preserved for {posix_path} due to parse error: {err_msg}"
                    )
                    continue
                stale_files.append({"error": err_msg, "file": posix_path})
            file_facts[posix_path] = facts
            effective_hashes[posix_path] = current_hashes[posix_path]
            new_cache_entries[posix_path] = build_cache_entry(
                current_hashes[posix_path], facts
            )

    stale_files.sort(key=lambda s: s["file"])
    if not save_cache(repo_root, new_cache_entries):
        lkg_warnings.append("cache write failed; running with in-memory index")

    resolution = resolve_references(file_facts, repo_root)
    graph = build_graph(resolution, file_facts, repo_root)
    warnings = _collect_warnings(file_facts) + lkg_warnings + list(graph.warnings)
    _graph_cache[root_key] = (
        graph,
        file_facts,
        effective_hashes,
        current_config_hashes,
    )
    _stale_files_cache[root_key] = list(stale_files)
    _disk_entries_cache[root_key] = new_cache_entries
    return graph, warnings, stale_files


def ensure_graph(repo_root: Path) -> tuple[BlastGraph, list[str]]:
    """Return a fresh BlastGraph and any deterministic indexing warnings."""
    graph, warnings, _ = ensure_graph_state(repo_root)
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
    change_type: str = "signature",
    mutation_kind: str = "breaking_change",
    max_tokens: int = DEFAULT_MAX_TOKENS,
    calibrated: bool = False,
    output_profile: Literal["full", "compact"] = "full",
    profile: Literal["full", "core"] = "full",
) -> dict[str, Any]:
    """Synchronous implementation of consolidated ``get_blast_radius``."""
    repo_root_resolved: Path | None = None
    prediction_objs: list[Any] | None = None
    try:
        repo_root = resolve_repo_root(
            repo_path, mcp_roots=mcp_roots, hint_filepath=filepath
        )
        repo_root_resolved = repo_root
        rel_filepath = normalize_rel_filepath(filepath, repo_root)
        parsed_lines = parse_modified_lines(modified_lines)
        graph, warnings, stale_files = ensure_graph_state(repo_root)
        validate_risk_target(rel_filepath, parsed_lines, graph)
        _, mem_facts, mem_hashes, _ = _graph_cache[str(repo_root.resolve())]
        result = compute_blast_radius(
            rel_filepath,
            parsed_lines,
            graph,
            cap=cap,
            repo_root=repo_root,
            change_type=change_type,
            mutation_kind=mutation_kind,
            max_tokens=max_tokens,
            file_facts=mem_facts,
        )
        breaking = _compute_blast_radius_full(rel_filepath, parsed_lines, graph, repo_root)
        risk_res = score_prediction(breaking, graph, cap, repo_root, calibrated)
        static_affected_files = {
            str(entry.get("file", ""))
            for entry in result.get("affected", [])
            if isinstance(entry, dict)
        }
        co_change_files = get_cochange_suggestions(
            repo_root,
            rel_filepath,
            exclude_files=static_affected_files,
        )
        result["calibrated"] = risk_res["calibrated"]
        result["co_change_files"] = co_change_files
        result["contracts"] = risk_res["hidden_contracts"]
        result["risk_factors"] = risk_res["factors"]
        result["risk_level"] = risk_res["risk_level"]
        result["risk_score"] = risk_res["risk_score"]
        result["stale_files"] = stale_files
        result["total_contracts"] = risk_res["total_contracts"]
        warnings = list(warnings) + list(risk_res.get("warnings", []))

        if any(item["file"] == rel_filepath for item in stale_files):
            warnings.append("pre-edit baseline unavailable for an unparseable target")
        else:
            prediction = breaking
            if (change_type, mutation_kind) != ("signature", "breaking_change"):
                prediction = _compute_blast_radius_full(
                    rel_filepath, parsed_lines, graph, repo_root, change_type, mutation_kind
                )
            _, symbols, _, sites, static_tests = prediction
            prediction_objs = list(sites)
            tests = result["test_files"]
            if len(tests) == cap and result["truncated"]:
                tests = [
                    asdict(t)
                    for t in merge_runtime_coverage_tests(
                        repo_root,
                        mem_facts,
                        symbols,
                        [s.key or s.qualified_name for s in sites],
                        static_tests,
                        graph=graph,
                    )
                ]
            high_fan_in = graph.high_fan_in_files()
            if not record_pre_edit_snapshot(
                repo_root,
                rel_filepath,
                mem_hashes[rel_filepath],
                mem_facts[rel_filepath],
                modified_lines=parsed_lines,
                change_type=change_type,
                mutation_kind=mutation_kind,
                target_symbols=[graph.display_name(s) for s in symbols],
                predicted_sites=[asdict(s) for s in sites],
                predicted_tests=tests,
                risk_factors=risk_res["factors"],
                breaking_files=sorted({s.file for s in breaking[3]}),
                edit_scope=result.get("edit_scope"),
                high_fan_in_files=high_fan_in,
            ):
                warnings.append("could not persist pre-edit baseline")
    except (ValueError, OSError) as exc:
        error_payload: dict[str, Any] = {
            "affected": [],
            "blind_spots": [],
            "boundary_violations": [],
            "calibrated": False,
            "change_type": change_type,
            "co_change_files": [],
            "contracts": [],
            "error": str(exc),
            "layer_2_modules": [],
            "mutation_kind": mutation_kind,
            "omitted_direct_sites": 0,
            "risk_factors": [],
            "risk_level": None,
            "risk_score": None,
            "risk_status": "unavailable",
            "source_definitions": [],
            "stale_files": [],
            "test_files": [],
            "total_affected": 0,
            "total_contracts": 0,
            "truncated": False,
        }
        if max_tokens >= 1:
            error_payload = enforce_response_budget(error_payload, max_tokens)
        if output_profile == "compact":
            return canonicalize_dict(
                project_blast_radius_compact(error_payload, max_tokens=max_tokens)
            )
        return canonicalize_dict(error_payload)
    if warnings:
        result["warnings"] = warnings
    result["omitted_direct_sites"] = int(result.get("omitted_direct_sites", 0))
    if output_profile == "compact":
        return canonicalize_dict(
            project_blast_radius_compact(
                result,
                affected_objs=prediction_objs,
                repo_root=repo_root_resolved,
                max_tokens=max_tokens,
                profile=profile,
            )
        )
    bounded = canonicalize_dict(enforce_response_budget(result, max_tokens))
    if profile == "core" and bounded.get("truncated") and "recovery_hint" not in bounded:
        bounded["recovery_hint"] = (
            "Truncated in core profile; inspect layer_2_modules and re-query get_blast_radius "
            "per target file, narrower modified_lines, or higher max_tokens."
        )
        bounded = canonicalize_dict(bounded)
    return bounded


def run_get_symbol_context(
    symbol: str,
    scope: str = "repo",
    include_body: bool = False,
    repo_path: str | None = None,
    cap: int = DEFAULT_CAP,
    mcp_roots: list[Path] | None = None,
    output_profile: Literal["full", "compact"] = "full",
) -> dict[str, Any]:
    """Synchronous implementation of consolidated ``get_symbol_context``."""
    try:
        repo_root = resolve_repo_root(repo_path, mcp_roots=mcp_roots)
        if not symbol or not symbol.strip():
            raise ValueError("symbol must not be empty")
        norm_scope = normalize_scope(scope, repo_root)
        graph, warnings = ensure_graph(repo_root)
        result = get_symbol_context_result(
            symbol,
            graph,
            scope=norm_scope,
            include_body=include_body,
            cap=cap,
            repo_root=repo_root,
        )
    except (ValueError, OSError) as exc:
        return canonicalize_dict({
            "ambiguous": False,
            "callers": [],
            "definitions": [],
            "error": str(exc),
            "grouped_callers": {},
            "symbol": symbol,
            "total_callers": 0,
            "truncated": False,
        })
    if warnings:
        result["warnings"] = warnings
    if output_profile == "compact":
        return canonicalize_dict(project_symbol_context_compact(result))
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
            "risk_level": None,
            "risk_score": None,
            "risk_status": "unavailable",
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
    run_typecheck: bool = True,
    repo_path: str | None = None,
    cap: int = DEFAULT_CAP,
    mcp_roots: list[Path] | None = None,
    output_profile: Literal["full", "compact"] = "full",
) -> dict[str, Any]:
    """Synchronous implementation of ``verify_edit_impact``."""
    try:
        repo_root = resolve_repo_root(
            repo_path, mcp_roots=mcp_roots, hint_filepath=filepath
        )
        graph, graph_warnings, stale_files = ensure_graph_state(repo_root)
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
            run_typecheck=run_typecheck,
            cap=cap,
        )
        result["stale_files"] = stale_files
    except (ValueError, OSError) as exc:
        return canonicalize_dict({
            "actual_changed_files": [],
            "actual_failed_files": [],
            "baseline_status": "unavailable",
            "ast_change_classifications": [],
            "boundary_violations": [],
            "calibration_recorded": False,
            "change_type_mismatch_warnings": [],
            "diff_containment_warnings": [],
            "error": str(exc),
            "file_precision": None,
            "file_recall": None,
            "hit_files": [],
            "missed_diagnostics": [],
            "missed_files": [],
            "missed_test_files": [],
            "passed_predicted_tests": [],
            "predicted_test_hits": [],
            "reconciled_affected_files": [],
            "runner": "unknown",
            "stale_files": [],
            "target_files": [],
            "test_recall": None,
            "truncated": False,
            "typecheck_checked_scope": [],
            "typecheck_diagnostics": [],
            "typecheck_notes": ["verification failed before typecheck"],
            "typecheck_outside_prediction_errors": {"count": 0, "sample": []},
            "typecheck_skipped_scope": [],
            "typecheck_status": "skipped",
            "unmodified_predicted_files": [],
        })
    merged_warnings = list(graph_warnings) + list(result.get("warnings", []))
    if merged_warnings:
        result["warnings"] = merged_warnings
    if output_profile == "compact":
        return canonicalize_dict(project_verify_compact(result))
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


def _supports_structured_output_kwarg(server_obj: MCPServer) -> bool:
    """Return True if installed mcp SDK's ``tool()`` supports ``structured_output``."""
    try:
        return "structured_output" in inspect.signature(server_obj.tool).parameters
    except (ValueError, TypeError):
        return False


def _compact_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _resolve_profile_env() -> tuple[Literal["full", "core"], Literal["full", "compact"]]:
    raw_prof = os.environ.get("BLASTRADIUS_PROFILE", "full").strip().lower()
    raw_out = os.environ.get("BLASTRADIUS_OUTPUT_PROFILE", "full").strip().lower()
    prof: Literal["full", "core"] = "core" if raw_prof == "core" else "full"
    out_prof: Literal["full", "compact"] = "compact" if raw_out == "compact" else "full"
    return prof, out_prof


def create_mcp_server(
    profile: Literal["full", "core"] = "full",
    output_profile: Literal["full", "compact"] = "full",
) -> MCPServer:
    """Construct an MCPServer with the requested tool profile and output serialization."""
    server_obj = MCPServer("BlastRadius")
    use_compact = output_profile == "compact"
    has_struct_flag = _supports_structured_output_kwarg(server_obj)

    def _reg_kwargs(annotations: Any) -> dict[str, Any]:
        kw: dict[str, Any] = {"annotations": annotations}
        if use_compact and has_struct_flag:
            kw["structured_output"] = False
        return kw

    if use_compact:

        @server_obj.tool(name="get_blast_radius", **_reg_kwargs(_READ_ONLY_TOOL))
        async def get_blast_radius_compact(
            filepath: str,
            modified_lines: int | list[int] | str,
            change_type: str = "signature",
            mutation_kind: str = "breaking_change",
            max_tokens: int = DEFAULT_MAX_TOKENS,
            calibrated: bool = False,
            repo_path: str | None = None,
            ctx: Context | None = None,
        ) -> str:
            """Return impact, tests, risk score, contracts, blind spots, and edit scope."""
            roots = await _extract_mcp_roots(ctx) if repo_path is None else []
            return _compact_json(
                run_get_blast_radius(
                    filepath=filepath,
                    modified_lines=modified_lines,
                    change_type=change_type,
                    mutation_kind=mutation_kind,
                    max_tokens=max_tokens,
                    calibrated=calibrated,
                    repo_path=repo_path,
                    mcp_roots=roots,
                    output_profile="compact",
                    profile=profile,
                )
            )

        @server_obj.tool(name="verify_edit_impact", **_reg_kwargs(_CALIBRATION_WRITE_TOOL))
        async def verify_edit_impact_compact(
            filepath: str | None = None,
            modified_lines: int | list[int] | str | None = None,
            diff_text: str | None = None,
            test_output: str = "",
            failed_tests: list[str] | None = None,
            passed_tests: list[str] | None = None,
            record_calibration: bool = False,
            run_typecheck: bool = True,
            repo_path: str | None = None,
            ctx: Context | None = None,
        ) -> str:
            """Verify diff containment, AST change type, typecheck diagnostics, and test impact."""
            roots = await _extract_mcp_roots(ctx) if repo_path is None else []
            return _compact_json(
                run_verify_edit_impact(
                    filepath=filepath,
                    modified_lines=modified_lines,
                    diff_text=diff_text,
                    test_output=test_output,
                    failed_tests=failed_tests,
                    passed_tests=passed_tests,
                    record_calibration=record_calibration,
                    run_typecheck=run_typecheck,
                    repo_path=repo_path,
                    mcp_roots=roots,
                    output_profile="compact",
                )
            )

        if profile == "full":

            @server_obj.tool(name="get_symbol_context", **_reg_kwargs(_READ_ONLY_TOOL))
            async def get_symbol_context_compact(
                symbol: str,
                scope: str = "repo",
                include_body: bool = False,
                repo_path: str | None = None,
                ctx: Context | None = None,
            ) -> str:
                """Return signature, schema/JSX props, optional body, and callers for a symbol."""
                roots = await _extract_mcp_roots(ctx) if repo_path is None else []
                return _compact_json(
                    run_get_symbol_context(
                        symbol=symbol,
                        scope=scope,
                        include_body=include_body,
                        repo_path=repo_path,
                        mcp_roots=roots,
                        output_profile="compact",
                    )
                )

            @server_obj.tool(name="trace_error", **_reg_kwargs(_READ_ONLY_TOOL))
            async def trace_error_compact(
                traceback_text: str,
                repo_path: str | None = None,
                ctx: Context | None = None,
            ) -> str:
                """Map pasted stack frames to definitions, direct callers, and affected tests."""
                roots = await _extract_mcp_roots(ctx) if repo_path is None else []
                return _compact_json(
                    run_trace_error(
                        traceback_text=traceback_text, repo_path=repo_path, mcp_roots=roots
                    )
                )

            @server_obj.tool(name="get_architecture_view", **_reg_kwargs(_READ_ONLY_TOOL))
            async def get_architecture_view_compact(
                view: str = "summary",
                scope: str = "repo",
                repo_path: str | None = None,
                layer_rules: dict[str, Any] | None = None,
                ctx: Context | None = None,
            ) -> str:
                """Return read-only graph architecture or calibration views across the repo."""
                roots = await _extract_mcp_roots(ctx) if repo_path is None else []
                return _compact_json(
                    run_get_architecture_view(
                        view=view,
                        scope=scope,
                        repo_path=repo_path,
                        layer_rules=layer_rules,
                        mcp_roots=roots,
                    )
                )

        return server_obj

    @server_obj.tool(**_reg_kwargs(_READ_ONLY_TOOL))
    async def get_blast_radius(
        filepath: str,
        modified_lines: int | list[int] | str,
        change_type: str = "signature",
        mutation_kind: str = "breaking_change",
        max_tokens: int = DEFAULT_MAX_TOKENS,
        calibrated: bool = False,
        repo_path: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Return impact, tests, risk score, contracts, blind spots, and edit scope."""
        roots = await _extract_mcp_roots(ctx) if repo_path is None else []
        return run_get_blast_radius(
            filepath=filepath,
            modified_lines=modified_lines,
            change_type=change_type,
            mutation_kind=mutation_kind,
            max_tokens=max_tokens,
            calibrated=calibrated,
            repo_path=repo_path,
            mcp_roots=roots,
            output_profile="full",
            profile=profile,
        )

    @server_obj.tool(**_reg_kwargs(_CALIBRATION_WRITE_TOOL))
    async def verify_edit_impact(
        filepath: str | None = None,
        modified_lines: int | list[int] | str | None = None,
        diff_text: str | None = None,
        test_output: str = "",
        failed_tests: list[str] | None = None,
        passed_tests: list[str] | None = None,
        record_calibration: bool = False,
        run_typecheck: bool = True,
        repo_path: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Verify diff containment, AST change type, typecheck diagnostics, and test impact."""
        roots = await _extract_mcp_roots(ctx) if repo_path is None else []
        return run_verify_edit_impact(
            filepath=filepath,
            modified_lines=modified_lines,
            diff_text=diff_text,
            test_output=test_output,
            failed_tests=failed_tests,
            passed_tests=passed_tests,
            record_calibration=record_calibration,
            run_typecheck=run_typecheck,
            repo_path=repo_path,
            mcp_roots=roots,
            output_profile="full",
        )

    if profile == "full":

        @server_obj.tool(**_reg_kwargs(_READ_ONLY_TOOL))
        async def get_symbol_context(
            symbol: str,
            scope: str = "repo",
            include_body: bool = False,
            repo_path: str | None = None,
            ctx: Context | None = None,
        ) -> dict[str, Any]:
            """Return signature, schema/JSX props, optional body, and callers for a symbol."""
            roots = await _extract_mcp_roots(ctx) if repo_path is None else []
            return run_get_symbol_context(
                symbol=symbol,
                scope=scope,
                include_body=include_body,
                repo_path=repo_path,
                mcp_roots=roots,
                output_profile="full",
            )

        @server_obj.tool(**_reg_kwargs(_READ_ONLY_TOOL))
        async def trace_error(
            traceback_text: str,
            repo_path: str | None = None,
            ctx: Context | None = None,
        ) -> dict[str, Any]:
            """Map pasted stack frames to definitions, direct callers, and affected tests."""
            roots = await _extract_mcp_roots(ctx) if repo_path is None else []
            return run_trace_error(
                traceback_text=traceback_text,
                repo_path=repo_path,
                mcp_roots=roots,
            )

        @server_obj.tool(**_reg_kwargs(_READ_ONLY_TOOL))
        async def get_architecture_view(
            view: str = "summary",
            scope: str = "repo",
            repo_path: str | None = None,
            layer_rules: dict[str, Any] | None = None,
            ctx: Context | None = None,
        ) -> dict[str, Any]:
            """Return read-only graph architecture or calibration views across the repository."""
            roots = await _extract_mcp_roots(ctx) if repo_path is None else []
            return run_get_architecture_view(
                view=view,
                scope=scope,
                repo_path=repo_path,
                layer_rules=layer_rules,
                mcp_roots=roots,
            )

    return server_obj


_INIT_PROFILE, _INIT_OUTPUT_PROFILE = _resolve_profile_env()
mcp = create_mcp_server(profile=_INIT_PROFILE, output_profile=_INIT_OUTPUT_PROFILE)


async def get_blast_radius(
    filepath: str,
    modified_lines: int | list[int] | str,
    change_type: str = "signature",
    mutation_kind: str = "breaking_change",
    max_tokens: int = DEFAULT_MAX_TOKENS,
    calibrated: bool = False,
    repo_path: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Return impact, tests, risk score, contracts, blind spots, and edit scope."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_get_blast_radius(
        filepath=filepath,
        modified_lines=modified_lines,
        change_type=change_type,
        mutation_kind=mutation_kind,
        max_tokens=max_tokens,
        calibrated=calibrated,
        repo_path=repo_path,
        mcp_roots=roots,
    )


async def verify_edit_impact(
    filepath: str | None = None,
    modified_lines: int | list[int] | str | None = None,
    diff_text: str | None = None,
    test_output: str = "",
    failed_tests: list[str] | None = None,
    passed_tests: list[str] | None = None,
    record_calibration: bool = False,
    run_typecheck: bool = True,
    repo_path: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Verify diff containment, AST change type, typecheck diagnostics, and test impact."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_verify_edit_impact(
        filepath=filepath,
        modified_lines=modified_lines,
        diff_text=diff_text,
        test_output=test_output,
        failed_tests=failed_tests,
        passed_tests=passed_tests,
        record_calibration=record_calibration,
        run_typecheck=run_typecheck,
        repo_path=repo_path,
        mcp_roots=roots,
    )


async def get_symbol_context(
    symbol: str,
    scope: str = "repo",
    include_body: bool = False,
    repo_path: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Return signature, schema/JSX props, optional body, and callers for a symbol."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_get_symbol_context(
        symbol=symbol,
        scope=scope,
        include_body=include_body,
        repo_path=repo_path,
        mcp_roots=roots,
    )


async def trace_error(
    traceback_text: str,
    repo_path: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Map pasted stack frames to definitions, direct callers, and affected tests."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_trace_error(
        traceback_text=traceback_text,
        repo_path=repo_path,
        mcp_roots=roots,
    )


async def get_architecture_view(
    view: str = "summary",
    scope: str = "repo",
    repo_path: str | None = None,
    layer_rules: dict[str, Any] | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Return read-only graph architecture or calibration views across the repository."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return run_get_architecture_view(
        view=view,
        scope=scope,
        repo_path=repo_path,
        layer_rules=layer_rules,
        mcp_roots=roots,
    )


def main(
    profile: Literal["full", "core"] | None = None,
    output_profile: Literal["full", "compact"] | None = None,
) -> None:
    """Console entry point for the BlastRadius MCP server over stdio."""
    _configure_logging()
    env_prof, env_out = _resolve_profile_env()
    eff_prof = profile or env_prof
    eff_out = output_profile or env_out
    if (eff_prof, eff_out) == (_INIT_PROFILE, _INIT_OUTPUT_PROFILE):
        mcp.run()
    else:
        create_mcp_server(profile=eff_prof, output_profile=eff_out).run()


if __name__ == "__main__":
    main()
