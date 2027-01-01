"""MCP server exposing BlastRadius tools over stdio."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast

from blastradius import __version__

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

if TYPE_CHECKING:
    from blastradius.graph import BlastGraph

DEFAULT_CAP = 50
DEFAULT_MAX_TOKENS = 3500


def _canon(value: dict[str, Any]) -> dict[str, Any]:
    from blastradius.blast import canonicalize_dict

    return canonicalize_dict(value)


logger = logging.getLogger("blastradius")
_T = TypeVar("_T")
VALID_PROFILES: tuple[str, ...] = ("full", "core")
VALID_OUTPUT_PROFILES: tuple[str, ...] = ("full", "compact")
_READ_ONLY_TOOL: Any = None
_CALIBRATION_WRITE_TOOL: Any = None


def _get_tool_annotations() -> tuple[Any, Any]:
    global _READ_ONLY_TOOL, _CALIBRATION_WRITE_TOOL
    if _READ_ONLY_TOOL is None and ToolAnnotations is not None:
        _READ_ONLY_TOOL = ToolAnnotations.model_validate({
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        })
        _CALIBRATION_WRITE_TOOL = ToolAnnotations.model_validate({
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        })
    return _READ_ONLY_TOOL, _CALIBRATION_WRITE_TOOL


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
    from urllib.parse import unquote, urlparse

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
        valid = sorted({root.resolve() for root in mcp_roots if root.resolve().is_dir()},
                       key=lambda p: str(p))
        if hint_filepath and Path(hint_filepath).is_absolute():
            matching = [p for p in valid if Path(hint_filepath).resolve().is_relative_to(p)]
            if matching:
                return max(matching, key=lambda p: len(p.parts))
        if len(valid) == 1:
            return valid[0]
        if len(valid) > 1:
            raise ValueError("Multiple MCP roots available; pass repo_path")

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
        logger.warning("MCP session list_roots unavailable; using configured root: %s", exc)
        return []

    paths: list[Path] = []
    for root in getattr(result, "roots", []) or []:
        p = _file_uri_to_path(str(getattr(root, "uri", "")))
        if p is not None and p.is_dir():
            paths.append(p)
    return paths


def ensure_graph_state(repo_root: Path) -> tuple[BlastGraph, list[str], list[dict[str, str]]]:
    from blastradius import snapshot_service as _snap
    from blastradius.cache import build_cache_entry as _default_pack, save_cache as _default_save

    writer = globals().get("save_cache") or _default_save
    pack = globals().get("build_cache_entry") or _default_pack
    return _snap.ensure_graph_state(repo_root, writer=writer, pack=pack)


def ensure_graph(repo_root: Path) -> tuple[BlastGraph, list[str]]:
    """Return a fresh BlastGraph and any deterministic indexing warnings."""
    graph, warnings, _ = ensure_graph_state(repo_root)
    return graph, warnings


def run_get_symbol_callers(
    symbol_name: str,
    scope: str = "repo",
    repo_path: str | None = None,
    cap: int = DEFAULT_CAP,
    mcp_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Synchronous implementation of ``get_symbol_callers``."""
    from blastradius.blast import canonicalize_dict, get_symbol_callers_result, normalize_scope

    try:
        repo_root = resolve_repo_root(repo_path, mcp_roots=mcp_roots)
        if not symbol_name or not symbol_name.strip():
            raise ValueError("symbol_name must not be empty")
        norm_scope = normalize_scope(scope, repo_root)
        graph, warnings = ensure_graph(repo_root)
        result = get_symbol_callers_result(
            symbol_name, graph, scope=norm_scope, cap=cap, repo_root=repo_root
        )
    except (ValueError, OSError, KeyError) as exc:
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
    filepath: str | None = None,
    modified_lines: int | list[int] | str | None = None,
    repo_path: str | None = None,
    cap: int = DEFAULT_CAP,
    mcp_roots: list[Path] | None = None,
    change_type: str = "signature",
    mutation_kind: str = "breaking_change",
    max_tokens: int = DEFAULT_MAX_TOKENS,
    patch_budget: int | None = None,
    calibrated: bool = False,
    output_profile: Literal["full", "compact"] = "full",
    profile: Literal["full", "core"] = "full",
    view: str = "summary",
    symbol: str | None = None,
) -> dict[str, Any]:
    """Synchronous implementation of consolidated ``get_blast_radius``."""
    if patch_budget is not None and patch_budget < 1:
        raise ValueError("patch_budget must be positive")
    from blastradius import snapshot_service as _snap
    from dataclasses import asdict
    from blastradius.blast import (
        _compute_blast_radius_full as _default_full_blast,
        augment_route_consumers,
        canonicalize_dict,
        compute_blast_radius,
        resolve_blast_target,
    )
    _compute_full = globals().get("_compute_blast_radius_full") or _default_full_blast
    from blastradius.cache import _SESSION_SITE_CAP, record_pre_edit_snapshot
    from blastradius.compact_format import project_blast_radius_compact
    from blastradius.coverage_map import merge_runtime_coverage_tests
    from blastradius.git_cochange import get_cochange_suggestions
    from blastradius.indexer import read_source_file
    from blastradius.plan_format import build_plan_payload, record_mcp_seen_symbols
    from blastradius.response_budget import enforce_response_budget
    from blastradius.risk import score_prediction, validate_risk_target

    compact_view = cast(Literal["summary", "evidence", "patch", "plan"], view)
    repo_root_resolved: Path | None = None
    prediction_objs: list[Any] | None = None
    resolved_sym: str | None = None
    indexed_files_count = 0
    try:
        if view not in ("summary", "evidence", "patch", "plan"):
            raise ValueError("view must be summary, evidence, patch, or plan")
        repo_root = resolve_repo_root(
            repo_path, mcp_roots=mcp_roots, hint_filepath=filepath
        )
        repo_root_resolved = repo_root
        for _attempt in range(2):
            try:
                graph, warnings, stale_files = ensure_graph_state(repo_root)
                target_res = resolve_blast_target(
                    graph,
                    repo_root,
                    filepath=filepath,
                    modified_lines=modified_lines,
                    symbol=symbol,
                )
                if not target_res.get("ok"):
                    if target_res.get("ambiguous"):
                        amb: dict[str, Any] = {
                            "ambiguous": True,
                            "candidates": target_res.get("candidates", []),
                            "symbol": target_res.get("symbol", ""),
                            "truncated": False,
                        }
                        if target_res.get("hint"):
                            amb["hint"] = target_res["hint"]
                        if output_profile == "compact":
                            return canonicalize_dict(
                                project_blast_radius_compact(
                                    amb, max_tokens=max_tokens, patch_budget=patch_budget
                                )
                            )
                        return canonicalize_dict(amb)
                    raise ValueError(str(target_res.get("error", "invalid blast target")))
                rel_filepath = str(target_res["filepath"])
                parsed_lines = list(target_res["lines"])
                resolved_sym = (
                    str(target_res["resolved_symbol"])
                    if target_res.get("resolved_symbol") is not None
                    else None
                )
                validate_risk_target(rel_filepath, parsed_lines, graph)
                cached = _snap.cached_graph_state(repo_root)
                mem_facts = cached[1] if cached is not None else {}
                mem_hashes = cached[2] if cached is not None else {}
                indexed_files_count = len(mem_facts) if mem_facts else len(graph._file_facts)
                prediction = _compute_full(
                    rel_filepath, parsed_lines, graph, repo_root, change_type, mutation_kind
                )
                if target_res.get("resolved_route") is not None:
                    augment_route_consumers(
                        graph,
                        rel_filepath,
                        target_res["resolved_route"],
                        repo_root,
                        prediction[3],
                    )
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
                    full_result=prediction,
                )
                is_breaking_default = (change_type, mutation_kind) == (
                    "signature", "breaking_change"
                )
                breaking = (
                    prediction
                    if is_breaking_default
                    else _compute_full(rel_filepath, parsed_lines, graph, repo_root)
                )
                risk_res = score_prediction(breaking, graph, cap, repo_root, calibrated)
                break
            except ValueError as exc:
                from blastradius.sqlite_errors import CacheCorruptionError

                if not isinstance(exc, CacheCorruptionError) or _attempt == 1:
                    raise
                from blastradius.sqlite_cache import save_sqlite_delta

                _snap.invalidate_cached_graph_state(repo_root)
                try:
                    save_sqlite_delta(repo_root, reset_all=True)
                except OSError:
                    pass
        static_affected_files = {
            str(entry.get("file", ""))
            for entry in result.get("affected", [])
            if isinstance(entry, dict)
        }
        if view == "plan" and output_profile == "compact":
            co_change_files: list[dict[str, Any]] = []
        else:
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
        result["risk_heuristic"] = True
        result["risk_score"] = risk_res["risk_score"]
        result["stale_files"] = stale_files
        result["total_contracts"] = risk_res["total_contracts"]
        warnings = list(warnings) + list(risk_res.get("warnings", []))

        if any(item["file"] == rel_filepath for item in stale_files):
            warnings.append("pre-edit baseline unavailable for an unparseable target")
        else:
            _, symbols, _, sites, static_tests = prediction
            prediction_objs = list(sites)
            tests = result["test_files"]
            if len(tests) == cap:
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
            target_hash = mem_hashes.get(rel_filepath)
            target_facts = mem_facts.get(rel_filepath)
            target_syms_disp = [graph.display_name(s) for s in symbols]
            record_mcp_seen_symbols(
                repo_root,
                rel_filepath,
                target_syms_disp + ([resolved_sym] if resolved_sym else []),
            )
            if target_hash is None or target_facts is None:
                warnings.append("pre-edit baseline unavailable for an unindexed target")
            elif not record_pre_edit_snapshot(
                repo_root,
                rel_filepath,
                target_hash,
                target_facts,
                source=read_source_file(repo_root / rel_filepath, repo_root)[1],
                modified_lines=parsed_lines,
                change_type=change_type,
                mutation_kind=mutation_kind,
                target_symbols=target_syms_disp,
                predicted_sites=[asdict(s) for s in sites[:_SESSION_SITE_CAP]],
                total_predicted_sites=len(sites),
                predicted_tests=tests,
                risk_factors=risk_res["factors"],
                breaking_files=sorted({s.file for s in breaking[3]}),
                edit_scope=result.get("edit_scope"),
                high_fan_in_files=None,
                predicted_files=sorted({s.file for s in sites}),
                predicted_test_files=sorted(
                    {t["file"] for t in tests if isinstance(t, dict) and "file" in t}
                ),
            ):
                warnings.append("could not persist pre-edit baseline")
    except (ValueError, OSError, KeyError) as exc:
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
                project_blast_radius_compact(
                    error_payload, max_tokens=max_tokens, patch_budget=patch_budget
                )
            )
        return canonicalize_dict(error_payload)
    if warnings:
        result["warnings"] = warnings
    result["omitted_direct_sites"] = int(result.get("omitted_direct_sites", 0))
    if view == "plan":
        plan_obj, plan_trunc, plan_omitted = build_plan_payload(
            result,
            repo_root_resolved,
            indexed_files=indexed_files_count,
            max_tokens=max_tokens if max_tokens >= 1 else None,
            affected_objs=prediction_objs,
        )
        scan_sum = plan_obj.get("scan_summary") or {}
        result["plan"] = plan_obj
        result["truncated"] = bool(plan_trunc)
        result["omitted_direct_sites"] = int(plan_omitted)
        result["direct_callers_complete"] = bool(
            scan_sum.get("direct_callers_complete", not bool(plan_trunc))
        )
        result["overflow_omitted_count"] = int(scan_sum.get("overflow_omitted_count", 0))
        result["target"] = {
            "file": rel_filepath,
            "lines": parsed_lines,
            "symbol": resolved_sym,
        }
    if output_profile == "compact":
        return canonicalize_dict(
            project_blast_radius_compact(
                result,
                affected_objs=prediction_objs,
                repo_root=repo_root_resolved,
                max_tokens=max_tokens,
                patch_budget=patch_budget,
                profile=profile,
                view=compact_view,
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
    from blastradius.blast import canonicalize_dict, get_symbol_context_result, normalize_scope
    from blastradius.compact_format import project_symbol_context_compact

    try:
        repo_root = resolve_repo_root(repo_path, mcp_roots=mcp_roots)
        if not symbol or not symbol.strip():
            raise ValueError("symbol must not be empty")
        norm_scope = normalize_scope(scope, repo_root)
        for _attempt in range(2):
            try:
                graph, warnings = ensure_graph(repo_root)
                result = get_symbol_context_result(
                    symbol,
                    graph,
                    scope=norm_scope,
                    include_body=include_body,
                    cap=cap,
                    repo_root=repo_root,
                )
                break
            except ValueError as exc:
                from blastradius import snapshot_service as _snap
                from blastradius.sqlite_errors import CacheCorruptionError

                if not isinstance(exc, CacheCorruptionError) or _attempt == 1:
                    raise
                from blastradius.sqlite_cache import save_sqlite_delta

                _snap.invalidate_cached_graph_state(repo_root)
                try:
                    save_sqlite_delta(repo_root, reset_all=True)
                except OSError:
                    pass
    except (ValueError, OSError, KeyError) as exc:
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
    from blastradius.blast import canonicalize_dict, get_type_definition_result

    try:
        repo_root = resolve_repo_root(repo_path, mcp_roots=mcp_roots)
        if not symbol or not symbol.strip():
            raise ValueError("symbol must not be empty")
        graph, warnings = ensure_graph(repo_root)
        result = get_type_definition_result(symbol, graph, cap=cap)
    except (ValueError, OSError, KeyError) as exc:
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
    from blastradius.blast import canonicalize_dict
    from blastradius.trace_error import trace_error_result

    try:
        repo_root = resolve_repo_root(repo_path, mcp_roots=mcp_roots)
        graph, graph_warnings = ensure_graph(repo_root)
        result = trace_error_result(traceback_text, graph, repo_root=repo_root, cap=cap)
    except (ValueError, OSError, KeyError) as exc:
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
    from blastradius.architecture import get_architecture_view_result
    from blastradius.blast import canonicalize_dict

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
    except (ValueError, OSError, KeyError) as exc:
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
    from blastradius.blast import canonicalize_dict, normalize_rel_filepath, parse_modified_lines
    from blastradius.risk import assess_change_risk_result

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
    except (ValueError, OSError, KeyError) as exc:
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
    from blastradius.blast import canonicalize_dict
    from blastradius.compact_format import project_verify_compact
    from blastradius.verify import verify_edit_impact_result

    filepath = filepath or None
    if isinstance(modified_lines, str) and not modified_lines.strip():
        modified_lines = None
    diff_text = diff_text or None
    try:
        repo_root = resolve_repo_root(
            repo_path, mcp_roots=mcp_roots, hint_filepath=filepath
        )
        for _attempt in range(2):
            try:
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
                break
            except ValueError as exc:
                from blastradius import snapshot_service as _snap
                from blastradius.sqlite_errors import CacheCorruptionError

                if not isinstance(exc, CacheCorruptionError) or _attempt == 1:
                    raise
                from blastradius.sqlite_cache import save_sqlite_delta

                _snap.invalidate_cached_graph_state(repo_root)
                try:
                    save_sqlite_delta(repo_root, reset_all=True)
                except OSError:
                    pass
        result["stale_files"] = stale_files
    except (ValueError, OSError, KeyError) as exc:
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
    from blastradius.blast import canonicalize_dict
    from blastradius.verify import get_calibration_status_result

    try:
        repo_root = resolve_repo_root(repo_path, mcp_roots=mcp_roots)
        result = get_calibration_status_result(repo_root)
    except (ValueError, OSError, KeyError) as exc:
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
    from blastradius.blast import canonicalize_dict
    from blastradius.risk import get_hidden_contracts_result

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
    except (ValueError, OSError, KeyError) as exc:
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
    import inspect

    try:
        return "structured_output" in inspect.signature(server_obj.tool).parameters
    except (ValueError, TypeError):
        return False


def _compact_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _has_running_loop() -> bool:
    """Return True when this thread is driving an asyncio event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


async def _offload(
    fn: Callable[..., _T], /, **kwargs: Any
) -> _T:
    """Run a synchronous tool body off the MCP event loop.

    When no loop is running (a caller driving the coroutine by hand), the body
    runs inline so synchronous test harnesses keep working exactly as before.
    """
    if not _has_running_loop():
        return fn(**kwargs)
    bound = functools.partial(fn, **kwargs)
    try:
        from anyio import to_thread as _anyio_to_thread

        return cast(_T, await _anyio_to_thread.run_sync(bound))
    except ImportError:
        return cast(_T, await asyncio.to_thread(bound))


def _resolve_profile_env() -> tuple[Literal["full", "core"], Literal["full", "compact"]]:
    raw_prof = os.environ.get("BLASTRADIUS_PROFILE", "full").strip().lower()
    raw_out = os.environ.get("BLASTRADIUS_OUTPUT_PROFILE", "full").strip().lower()
    prof: Literal["full", "core"] = "core" if raw_prof == "core" else "full"
    out_prof: Literal["full", "compact"] = "compact" if raw_out == "compact" else "full"
    return prof, out_prof


def create_mcp_server(
    profile: Literal["full", "core"] = "full",
    output_profile: Literal["full", "compact"] = "full",
    view: Literal["summary", "evidence", "patch"] = "summary",
) -> MCPServer:
    """Construct an MCPServer with the requested tool profile and output serialization."""
    _READ_ONLY_TOOL, _CALIBRATION_WRITE_TOOL = _get_tool_annotations()
    try:
        server_obj = MCPServer("BlastRadius", version=__version__)
    except TypeError:  # pragma: no cover — mcp v1.x fallback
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
            filepath: str = "",
            modified_lines: int | list[int] | str = "",
            symbol: str = "",
            change_type: str = "signature",
            mutation_kind: str = "breaking_change",
            max_tokens: int = DEFAULT_MAX_TOKENS,
            patch_budget: int | None = None,
            calibrated: bool = False,
            view: str = view,
            repo_path: str | None = None,
            ctx: Context | None = None,
        ) -> str:
            """Pre-edit blast radius (symbol or filepath+lines; view=plan)."""
            roots = await _extract_mcp_roots(ctx) if repo_path is None else []
            return _compact_json(
                await _offload(
                    run_get_blast_radius,
                    filepath=filepath,
                    modified_lines=modified_lines,
                    symbol=symbol,
                    change_type=change_type,
                    mutation_kind=mutation_kind,
                    max_tokens=max_tokens,
                    patch_budget=patch_budget,
                    calibrated=calibrated,
                    repo_path=repo_path,
                    mcp_roots=roots,
                    output_profile="compact",
                    profile=profile,
                    view=view,
                )
            )

        @server_obj.tool(name="verify_edit_impact", **_reg_kwargs(_READ_ONLY_TOOL))
        async def verify_edit_impact_compact(
            filepath: str = "",
            modified_lines: int | list[int] | str = "",
            diff_text: str = "",
            test_output: str = "",
            failed_tests: list[str] | None = None,
            passed_tests: list[str] | None = None,
            record_calibration: bool = False,
            run_typecheck: bool = True,
            repo_path: str | None = None,
            ctx: Context | None = None,
        ) -> str:
            """Verify diff, typecheck, tests."""
            roots = await _extract_mcp_roots(ctx) if repo_path is None else []
            return _compact_json(
                await _offload(
                    run_verify_edit_impact,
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
                """Symbol signature, props, callers."""
                roots = await _extract_mcp_roots(ctx) if repo_path is None else []
                return _compact_json(
                    await _offload(
                        run_get_symbol_context,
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
                """Traceback to callers and tests."""
                roots = await _extract_mcp_roots(ctx) if repo_path is None else []
                return _compact_json(
                    await _offload(
                        run_trace_error,
                        traceback_text=traceback_text,
                        repo_path=repo_path,
                        mcp_roots=roots,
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
                """Architecture or calibration."""
                roots = await _extract_mcp_roots(ctx) if repo_path is None else []
                return _compact_json(
                    await _offload(
                        run_get_architecture_view,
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
        filepath: str = "",
        modified_lines: int | list[int] | str = "",
        symbol: str = "",
        change_type: str = "signature",
        mutation_kind: str = "breaking_change",
        max_tokens: int = DEFAULT_MAX_TOKENS,
        calibrated: bool = False,
        view: str = view,
        repo_path: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Pre-edit blast radius (symbol or filepath+lines; view=plan)."""
        roots = await _extract_mcp_roots(ctx) if repo_path is None else []
        return await _offload(
            run_get_blast_radius,
            filepath=filepath,
            modified_lines=modified_lines,
            symbol=symbol,
            change_type=change_type,
            mutation_kind=mutation_kind,
            max_tokens=max_tokens,
            calibrated=calibrated,
            repo_path=repo_path,
            mcp_roots=roots,
            output_profile="full",
            profile=profile,
            view=view,
        )

    @server_obj.tool(**_reg_kwargs(_READ_ONLY_TOOL))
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
        """Verify diff, typecheck, and tests."""
        roots = await _extract_mcp_roots(ctx) if repo_path is None else []
        return await _offload(
            run_verify_edit_impact,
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
            """Symbol signature, props, and callers."""
            roots = await _extract_mcp_roots(ctx) if repo_path is None else []
            return await _offload(
                run_get_symbol_context,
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
            """Traceback to callers and tests."""
            roots = await _extract_mcp_roots(ctx) if repo_path is None else []
            return await _offload(
                run_trace_error,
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
            """Architecture or calibration summary."""
            roots = await _extract_mcp_roots(ctx) if repo_path is None else []
            return await _offload(
                run_get_architecture_view,
                view=view,
                scope=scope,
                repo_path=repo_path,
                layer_rules=layer_rules,
                mcp_roots=roots,
            )

    return server_obj


async def get_blast_radius(
    filepath: str | None = None,
    modified_lines: int | list[int] | str | None = None,
    symbol: str | None = None,
    change_type: str = "signature",
    mutation_kind: str = "breaking_change",
    max_tokens: int = DEFAULT_MAX_TOKENS,
    calibrated: bool = False,
    view: str = "summary",
    repo_path: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Call BEFORE rg/Edit. Pass symbol or filepath+lines; view=plan gives edit-order brief."""
    roots = await _extract_mcp_roots(ctx) if repo_path is None else []
    return await _offload(
        run_get_blast_radius,
        filepath=filepath,
        modified_lines=modified_lines,
        symbol=symbol,
        change_type=change_type,
        mutation_kind=mutation_kind,
        max_tokens=max_tokens,
        calibrated=calibrated,
        view=view,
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
    return await _offload(
        run_verify_edit_impact,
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
    return await _offload(
        run_get_symbol_context,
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
    return await _offload(
        run_trace_error,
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
    return await _offload(
        run_get_architecture_view,
        view=view,
        scope=scope,
        repo_path=repo_path,
        layer_rules=layer_rules,
        mcp_roots=roots,
    )


def __getattr__(name: str) -> Any:
    """Lazily expose snapshot caches, codecs, and default MCP instance without slowing startup."""
    if name == "mcp":
        prof, out_prof = _resolve_profile_env()
        srv = create_mcp_server(profile=prof, output_profile=out_prof)
        globals()["mcp"] = srv
        return srv
    if name in (
        "snapshot_service",
        "_graph_cache",
        "_stale_files_cache",
        "_disk_entries_cache",
        "_collect_config_hashes",
    ):
        from blastradius import snapshot_service as _snap

        return _snap if name == "snapshot_service" else getattr(_snap, name)
    if name in ("save_cache", "build_cache_entry"):
        from blastradius import cache as _cache

        return getattr(_cache, name)
    if name in ("_compute_blast_radius_full", "canonicalize_dict"):
        from blastradius import blast as _blast

        return getattr(_blast, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main(
    profile: Literal["full", "core"] | None = None,
    output_profile: Literal["full", "compact"] | None = None,
    view: Literal["summary", "evidence", "patch"] = "summary",
) -> None:
    """Console entry point for the BlastRadius MCP server over stdio."""
    _configure_logging()
    env_prof, env_out = _resolve_profile_env()
    eff_prof = profile or env_prof
    eff_out = output_profile or env_out
    if eff_prof == "core" and eff_out == "compact":
        from blastradius.core_stdio import run as run_core_stdio

        run_core_stdio()
        return
    existing = globals().get("mcp")
    if (
        existing is not None
        and view == "summary"
        and (eff_prof, eff_out) == _resolve_profile_env()
    ):
        existing.run()
    elif profile is None and output_profile is None and view == "summary":
        __getattr__("mcp").run()
    else:
        create_mcp_server(profile=eff_prof, output_profile=eff_out, view=view).run()


if __name__ == "__main__":
    main()
