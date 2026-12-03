"""Optional read-only CLI typechecker runner for verify_edit_impact."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from blastradius.blast import resolve_contained_path
from blastradius.indexer import TS_EXTENSIONS

_TSC_DIAG_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),\d+\):\s*(?P<severity>error|warning)\s+"
    r"(?P<code>TS\d+):\s*(?P<message>.+)$"
)


def contain_rel(raw_path: str, repo_root: Path, base_dir: Path | None = None) -> str | None:
    """Resolve a diagnostic path strictly within repo_root and return POSIX relative path."""
    root_res = repo_root.resolve()
    try:
        cand = Path(raw_path.strip().replace("\\", "/"))
        if not cand.is_absolute() and base_dir is not None:
            cand = base_dir / cand
        resolved = (
            cand.resolve()
            if cand.is_absolute()
            else resolve_contained_path(raw_path, root_res)
        )
        if not resolved.is_relative_to(root_res):
            return None
        rel = resolved.relative_to(root_res).as_posix()
        return None if rel in ("", ".") else rel
    except (ValueError, OSError):
        return None


def find_nearest_tsconfig(repo_root: Path, ts_files: list[str]) -> Path | None:
    """Find the closest enclosing tsconfig.json for edited TypeScript files."""
    root_res = repo_root.resolve()
    for rel in ts_files:
        cur = (root_res / rel).parent
        while cur.is_relative_to(root_res):
            cand = cur / "tsconfig.json"
            if cand.is_file():
                return cand
            if cur == root_res:
                break
            cur = cur.parent
    root_cfg = root_res / "tsconfig.json"
    return root_cfg if root_cfg.is_file() else None


def parse_basedpyright_output(
    raw_stdout: str,
    repo_root: Path,
    relevant_files: set[str],
    *,
    tool_name: str = "basedpyright",
) -> list[dict[str, Any]]:
    """Parse JSON stdout from ``basedpyright --outputjson`` / ``pyright --outputjson``."""
    payload = json.loads(raw_stdout or "{}")
    out: list[dict[str, Any]] = []
    for diag in payload.get("generalDiagnostics", []):
        rel = contain_rel(str(diag.get("file", "")), repo_root)
        if rel is None or rel not in relevant_files:
            continue
        rng = diag.get("range", {})
        start = rng.get("start", {}) if isinstance(rng, dict) else {}
        line = int(start.get("line", 0)) + 1
        out.append({
            "file": rel,
            "line": line,
            "message": str(diag.get("message", "")).strip(),
            "severity": str(diag.get("severity", "error")).lower(),
            "tool": tool_name,
        })
    return out


def parse_tsc_output(
    raw_output: str,
    repo_root: Path,
    tsconfig_dir: Path,
    relevant_files: set[str],
) -> list[dict[str, Any]]:
    """Parse text output from ``tsc --noEmit --pretty false``."""
    out: list[dict[str, Any]] = []
    for raw_line in raw_output.splitlines():
        m = _TSC_DIAG_RE.match(raw_line.strip())
        if not m:
            continue
        rel = contain_rel(m.group("file"), repo_root, base_dir=tsconfig_dir)
        if rel is None or rel not in relevant_files:
            continue
        out.append({
            "file": rel,
            "line": int(m.group("line")),
            "message": f"{m.group('code')}: {m.group('message').strip()}",
            "severity": m.group("severity").lower(),
            "tool": "tsc",
        })
    return out


def execute_cli_typecheck(
    repo_root: Path,
    relevant_files: set[str],
    *,
    enabled: bool = True,
    which_fn: Callable[[str], str | None],
    run_fn: Callable[..., Any],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run optional read-only basedpyright/pyright and tsc on relevant files."""
    if not enabled:
        return [], []

    diagnostics: list[dict[str, Any]] = []
    notes: list[str] = []
    py_files = sorted(f for f in relevant_files if f.endswith(".py") and (repo_root / f).is_file())
    ts_files = sorted(
        f for f in relevant_files if f.endswith(TS_EXTENSIONS) and (repo_root / f).is_file()
    )

    if py_files:
        py_tool_name = ""
        py_bin = which_fn("basedpyright")
        if py_bin is not None:
            py_tool_name = "basedpyright"
        else:
            py_bin = which_fn("pyright")
            if py_bin is not None:
                py_tool_name = "pyright"

        if py_bin is not None:
            try:
                proc = run_fn(
                    [py_bin, "--outputjson", *py_files],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    check=False,
                )
                diagnostics.extend(
                    parse_basedpyright_output(
                        proc.stdout or "{}",
                        repo_root,
                        relevant_files,
                        tool_name=py_tool_name,
                    )
                )
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
                notes.append(f"{py_tool_name} failed ({exc}); skipped Python typecheck")
        else:
            notes.append("basedpyright/pyright unavailable on PATH; skipped Python typecheck")

    if ts_files:
        tsc_bin = which_fn("tsc")
        tsconfig = find_nearest_tsconfig(repo_root, ts_files)
        if tsc_bin is not None and tsconfig is not None:
            try:
                proc = run_fn(
                    [tsc_bin, "--noEmit", "--pretty", "false"],
                    cwd=str(tsconfig.parent),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                    check=False,
                )
                combined_out = (proc.stdout or "") + "\n" + (proc.stderr or "")
                diagnostics.extend(
                    parse_tsc_output(
                        combined_out,
                        repo_root,
                        tsconfig.parent,
                        relevant_files,
                    )
                )
            except (OSError, subprocess.SubprocessError) as exc:
                notes.append(f"tsc failed ({exc}); skipped TypeScript typecheck")
        else:
            notes.append("tsc or tsconfig.json unavailable; skipped TypeScript typecheck")

    diagnostics.sort(key=lambda d: (d["file"], d["line"], d["tool"], d["message"]))
    return diagnostics, notes
