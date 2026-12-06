"""Stack trace parsing and in-repo blast/caller resolution for ``trace_error``."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from blastradius.blast import (
    DEFAULT_CAP,
    canonicalize_dict,
    find_definitions_at_lines,
)
from blastradius.graph import CONFIDENCE_ORDER, AffectedInfo, BlastGraph

_PY_FRAME_RE = re.compile(
    r'^\s*File "(?P<path>[^"]+)", line (?P<line>\d+)(?:, in (?P<symbol>.+))?$'
)
_JS_PAREN_FRAME_RE = re.compile(
    r"^\s*at\s+(?:async\s+)?(?P<symbol>.+?)\s+\((?P<loc>.+?):(?P<line>\d+)(?::(?P<col>\d+))?\)\s*$"
)
_JS_BARE_FRAME_RE = re.compile(
    r"^\s*at\s+(?:async\s+)?(?P<loc>\S+?):(?P<line>\d+)(?::(?P<col>\d+))?\s*$"
)
_FIREFOX_FRAME_RE = re.compile(
    r"^\s*(?P<symbol>[^@\s]*)@(?P<loc>.+?):(?P<line>\d+)(?::(?P<col>\d+))?\s*$"
)

_EXTERNAL_MARKERS: tuple[str, ...] = (
    "/node_modules/",
    "/site-packages/",
    "/dist-packages/",
    "/_next/static/",
)


@dataclass(frozen=True)
class StackFrame:
    """A single parsed stack trace frame."""

    raw_location: str
    line: int
    column: int | None = None
    frame_symbol: str = ""


def parse_traceback(traceback_text: str) -> list[StackFrame]:
    """Extract ordered stack frames from Python, V8/Node/React, or Firefox tracebacks."""
    frames: list[StackFrame] = []
    for raw_line in traceback_text.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        line = raw_line.rstrip()
        if not line:
            continue

        py_match = _PY_FRAME_RE.match(line)
        if py_match:
            frames.append(
                StackFrame(
                    raw_location=py_match.group("path").strip(),
                    line=int(py_match.group("line")),
                    column=None,
                    frame_symbol=(py_match.group("symbol") or "").strip(),
                )
            )
            continue

        js_paren = _JS_PAREN_FRAME_RE.match(line)
        if js_paren:
            frames.append(
                StackFrame(
                    raw_location=js_paren.group("loc").strip(),
                    line=int(js_paren.group("line")),
                    column=int(js_paren.group("col")) if js_paren.group("col") else None,
                    frame_symbol=js_paren.group("symbol").strip(),
                )
            )
            continue

        js_bare = _JS_BARE_FRAME_RE.match(line)
        if js_bare:
            frames.append(
                StackFrame(
                    raw_location=js_bare.group("loc").strip(),
                    line=int(js_bare.group("line")),
                    column=int(js_bare.group("col")) if js_bare.group("col") else None,
                    frame_symbol="",
                )
            )
            continue

        ff_match = _FIREFOX_FRAME_RE.match(line)
        if ff_match:
            frames.append(
                StackFrame(
                    raw_location=ff_match.group("loc").strip(),
                    line=int(ff_match.group("line")),
                    column=int(ff_match.group("col")) if ff_match.group("col") else None,
                    frame_symbol=ff_match.group("symbol").strip(),
                )
            )

    return frames


def _clean_frame_location(raw_loc: str) -> tuple[str, bool] | None:
    """Normalize bundler/browser URI prefixes into ``(cleaned_path, is_web_root)``."""
    loc = raw_loc.strip()
    if not loc or loc.startswith(("<", "node:", "internal/")):
        return None
    if loc in ("native", "<anonymous>"):
        return None

    is_web_root = False

    # Strip bundler prefixes before URL parsing.
    for prefix in (
        "webpack-internal:///(app-pages-browser)/./",
        "webpack-internal:///(app-pages-browser)/",
        "webpack-internal:///./",
        "webpack-internal:///",
        "webpack:///./",
        "webpack:///",
    ):
        if loc.startswith(prefix):
            loc = loc[len(prefix) :]
            break

    if loc.startswith(("http://", "https://")):
        parsed = urlparse(loc)
        loc = unquote(parsed.path or "")
        is_web_root = True
    elif loc.startswith("file://"):
        parsed = urlparse(loc)
        p = unquote(parsed.path or "")
        if len(p) >= 3 and p[0] == "/" and p[2] == ":":
            p = p[1:]
        loc = p
    else:
        # Strip cache-busting query/hash fragments from bundler paths like src/App.tsx?t=123
        loc = loc.split("?", 1)[0].split("#", 1)[0]

    loc = loc.replace("\\", "/")
    if loc.startswith("/@fs/"):
        loc = loc[4:]
        if len(loc) >= 3 and loc[0] == "/" and loc[2] == ":":
            loc = loc[1:]
        is_web_root = False

    lower = f"/{loc.lstrip('/')}"
    if any(marker in lower for marker in _EXTERNAL_MARKERS):
        return None
    if loc.startswith("node_modules/"):
        return None
    return loc, is_web_root


def _map_frame_to_repo(raw_loc: str, repo_root: Path) -> str | None:
    """Map a stack frame location safely inside repo_root, rejecting escapes/externals."""
    cleaned_info = _clean_frame_location(raw_loc)
    if cleaned_info is None:
        return None
    cleaned, is_web_root = cleaned_info

    root_resolved = repo_root.resolve()
    candidates: list[Path] = []
    if is_web_root:
        candidates.append(root_resolved / cleaned.lstrip("/"))
    else:
        p = Path(cleaned)
        if p.is_absolute():
            candidates.append(p)
        elif cleaned.startswith("/"):
            candidates.append(root_resolved / cleaned.lstrip("/"))
        else:
            candidates.append(root_resolved / cleaned.lstrip("./"))

    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if resolved.is_relative_to(root_resolved) and resolved.is_file():
            return resolved.relative_to(root_resolved).as_posix()

    return None


def trace_error_result(
    traceback_text: str,
    graph: BlastGraph,
    repo_root: Path,
    cap: int = DEFAULT_CAP,
) -> dict[str, Any]:
    """Map stack frames inside repo_root to enclosing definitions, callers, and tests."""
    if not traceback_text or not traceback_text.strip():
        raise ValueError("traceback_text must not be empty")
    if cap < 1:
        raise ValueError(f"cap must be >= 1, got {cap}")

    parsed_frames = parse_traceback(traceback_text)
    mapped_frames: list[dict[str, Any]] = []
    all_callers: list[dict[str, Any]] = []
    seen_caller_keys: set[tuple[str, str, str | None, int]] = set()
    all_source_defs: list[str] = []
    seen_source_defs: set[str] = set()
    external_count = 0

    for idx, frame in enumerate(parsed_frames):
        rel_file = _map_frame_to_repo(frame.raw_location, repo_root)
        if rel_file is None:
            external_count += 1
            continue

        if frame.line < 1:
            continue

        def_qns = find_definitions_at_lines(rel_file, frame.line, graph, repo_root=repo_root)
        enclosing_fn: str | None = None
        enclosing_qn: str | None = (
            graph.display_name(def_qns[0]) if def_qns else None
        )
        if def_qns:
            data = graph.get_node_data(def_qns[0])
            if data and data.get("kind") != "module":
                enclosing_fn = str(data.get("display_name", def_qns[0])).rsplit(".", 1)[-1]

        frame_callers: list[dict[str, Any]] = []
        for def_qn in def_qns:
            if def_qn not in seen_source_defs:
                seen_source_defs.add(def_qn)
                all_source_defs.append(def_qn)
            display = graph.display_name(def_qn)
            node_data = graph.get_node_data(def_qn) or {}
            definition_label = (
                f"{node_data.get('file', '')}::{display}"
                if graph.is_ambiguous_display(display)
                else display
            )
            for c in graph.get_callers(def_qn):
                c_dict = {
                    "confidence": c.confidence,
                    "definition": definition_label,
                    "enclosing_function": c.enclosing_function,
                    "file": c.file,
                    "line": c.line,
                    "snippet": c.snippet,
                }
                frame_callers.append(c_dict)
                ckey = (definition_label, c.file, c.enclosing_function, c.line)
                if ckey not in seen_caller_keys:
                    seen_caller_keys.add(ckey)
                    all_callers.append(c_dict)

        frame_callers.sort(
            key=lambda c: (
                CONFIDENCE_ORDER.get(c["confidence"], 99),
                c["file"],
                c["line"],
                c["definition"],
            )
        )
        entry: dict[str, Any] = {
            "direct_callers": frame_callers[:cap],
            "enclosing_function": enclosing_fn,
            "file": rel_file,
            "frame_index": idx,
            "frame_symbol": frame.frame_symbol or None,
            "line": frame.line,
            "qualified_name": enclosing_qn,
        }
        if frame.column is not None:
            entry["column"] = frame.column
        mapped_frames.append(entry)

    all_callers.sort(
        key=lambda c: (
            CONFIDENCE_ORDER.get(c["confidence"], 99),
            c["file"],
            c["line"],
            c["definition"],
            c["enclosing_function"] or "",
        )
    )

    affected_objs: list[AffectedInfo] = []
    seen_aff: set[tuple[Any, ...]] = set()
    for def_qn in all_source_defs:
        for dep in graph.get_reverse_dependencies(def_qn):
            akey = (dep.key or dep.qualified_name, dep.file, dep.function, dep.line)
            if akey not in seen_aff:
                seen_aff.add(akey)
                affected_objs.append(dep)

    test_files = graph.find_test_files(all_source_defs, affected_objs)
    total_callers = len(all_callers)
    truncated = len(mapped_frames) > cap or total_callers > cap or len(test_files) > cap

    result: dict[str, Any] = {
        "callers": all_callers[:cap],
        "external_frames": external_count,
        "frames": mapped_frames[:cap],
        "in_repo_frames": len(mapped_frames),
        "test_files": [
            {
                "confidence": tf.confidence,
                "file": tf.file,
                "references": tf.references,
            }
            for tf in test_files[:cap]
        ],
        "total_callers": total_callers,
        "total_frames": len(parsed_frames),
        "truncated": truncated,
    }
    if not parsed_frames:
        result["warnings"] = ["no stack frames parsed from traceback_text"]
    return canonicalize_dict(result)
