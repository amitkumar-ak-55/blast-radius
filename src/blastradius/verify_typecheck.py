"""Optional read-only CLI typechecker runner for verify_edit_impact."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from blastradius.blast import resolve_contained_path
from blastradius.indexer import TS_EXTENSIONS

_TSC_DIAG_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),\d+\):\s*(?P<severity>error|warning)\s+"
    r"(?P<code>TS\d+):\s*(?P<message>.+)$"
)
_TSC_NO_FILE_RE = re.compile(
    r"^(?:error|warning)\s+(?P<code>TS\d+):\s*(?P<message>.+)$"
)
_TSC_CONFIG_CODES: frozenset[str] = frozenset({"TS18003"})
_STATUS_PRECEDENCE: dict[str, int] = {
    "failed": 0,
    "errors_found": 1,
    "passed": 2,
    "skipped": 3,
}


@dataclass(frozen=True)
class TypecheckResult:
    """Combined CLI typecheck output, informational notes, failure messages, and status."""

    diagnostics: tuple[dict[str, Any], ...]
    notes: tuple[str, ...]
    failures: tuple[str, ...]
    status: str  # "passed" | "errors_found" | "failed" | "skipped"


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


def _is_tsc_config_diag(raw_file: str, code: str) -> bool:
    """Return True when a tsc diagnostic points to tsconfig or a TS5xxx/TS18003 config error."""
    base = Path(raw_file.strip().replace("\\", "/")).name.lower()
    if base.startswith("tsconfig") and base.endswith(".json"):
        return True
    return code.startswith("TS5") or code in _TSC_CONFIG_CODES


def _analyze_tsc_output(
    raw_output: str,
    repo_root: Path,
    tsconfig_dir: Path,
    relevant_files: set[str],
) -> tuple[list[dict[str, Any]], int, int, list[str]]:
    """Inspect all tsc lines, separating relevant, unedited, and config/tool diagnostics."""
    matched: list[dict[str, Any]] = []
    parsed_file_count = 0
    unedited_count = 0
    config_errors: list[str] = []
    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _TSC_DIAG_RE.match(line)
        if m:
            code = m.group("code")
            if _is_tsc_config_diag(m.group("file"), code):
                config_errors.append(f"{code}: {m.group('message').strip()}")
                continue
            parsed_file_count += 1
            rel = contain_rel(m.group("file"), repo_root, base_dir=tsconfig_dir)
            if rel is None or rel not in relevant_files:
                unedited_count += 1
                continue
            matched.append({
                "file": rel,
                "line": int(m.group("line")),
                "message": f"{code}: {m.group('message').strip()}",
                "severity": m.group("severity").lower(),
                "tool": "tsc",
            })
            continue
        m_global = _TSC_NO_FILE_RE.match(line)
        if m_global:
            config_errors.append(
                f"{m_global.group('code')}: {m_global.group('message').strip()}"
            )
    return matched, parsed_file_count, unedited_count, config_errors


def parse_tsc_output(
    raw_output: str,
    repo_root: Path,
    tsconfig_dir: Path,
    relevant_files: set[str],
) -> list[dict[str, Any]]:
    """Parse text output from ``tsc --noEmit --pretty false``."""
    matched, _, _, _ = _analyze_tsc_output(raw_output, repo_root, tsconfig_dir, relevant_files)
    return matched


def _combine_statuses(statuses: list[str]) -> str:
    """Combine per-language statuses: worst of failed > errors_found > passed, else skipped."""
    active = [s for s in statuses if s != "skipped"]
    if not active:
        return "skipped"
    return min(active, key=lambda s: _STATUS_PRECEDENCE.get(s, 99))


def _find_local_bin(
    search_dirs: tuple[Path, ...], names: tuple[str, ...]
) -> tuple[str, str] | None:
    """Find the first matching executable inside repo-local venv/node_modules dirs."""
    is_win = sys.platform.startswith("win")
    for tool_base in names:
        cands = (f"{tool_base}.exe", f"{tool_base}.cmd", tool_base) if is_win else (tool_base,)
        for directory in search_dirs:
            for fname in cands:
                cand = directory / fname
                if cand.is_file():
                    return tool_base, str(cand)
    return None


def _resolve_py_binary(
    repo_root: Path, which_fn: Callable[[str], str | None]
) -> tuple[str, str | None]:
    """Prefer repo-local .venv/venv basedpyright/pyright before falling back to PATH."""
    sub_dir = "Scripts" if sys.platform.startswith("win") else "bin"
    hit = _find_local_bin(
        (repo_root / ".venv" / sub_dir, repo_root / "venv" / sub_dir),
        ("basedpyright", "pyright"),
    )
    if hit is not None:
        return hit
    for name in ("basedpyright", "pyright"):
        if (global_hit := which_fn(name)) is not None:
            return name, global_hit
    return "", None


def _resolve_tsc_binary(
    repo_root: Path, tsconfig_dir: Path, which_fn: Callable[[str], str | None]
) -> str | None:
    """Prefer node_modules/.bin/tsc(.cmd) from tsconfig dir up to repo_root, then PATH."""
    root_res = repo_root.resolve()
    cur = tsconfig_dir.resolve()
    bin_dirs: list[Path] = []
    while cur.is_relative_to(root_res):
        bin_dirs.append(cur / "node_modules" / ".bin")
        if cur == root_res:
            break
        cur = cur.parent
    hit = _find_local_bin(tuple(bin_dirs), ("tsc",))
    return hit[1] if hit is not None else which_fn("tsc")


def _build_tool_cmd(bin_path: str, args: list[str]) -> list[str]:
    """Wrap Windows .cmd/.bat shims via cmd.exe /d /c so subprocess.run never hangs/fails."""
    if sys.platform.startswith("win") and bin_path.lower().endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", bin_path, *args]
    return [bin_path, *args]


def _run_py_typecheck(
    repo_root: Path,
    py_files: list[str],
    relevant_files: set[str],
    which_fn: Callable[[str], str | None],
    run_fn: Callable[..., Any],
) -> tuple[list[dict[str, Any]], list[str], list[str], str]:
    py_tool_name, py_bin = _resolve_py_binary(repo_root, which_fn)

    if py_bin is None:
        return [], ["basedpyright/pyright unavailable on PATH; skipped Python typecheck"], [], (
            "skipped"
        )

    try:
        proc = run_fn(
            _build_tool_cmd(py_bin, ["--outputjson", *py_files]),
            cwd=str(repo_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        payload = json.loads(proc.stdout or "{}")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        msg = f"{py_tool_name} failed ({exc}); Python type check did not run properly"
        return [], [msg], [msg], "failed"

    raw_diags = payload.get("generalDiagnostics", [])
    if not isinstance(raw_diags, list):
        msg = (
            f"{py_tool_name} returned invalid JSON schema; Python type check did not run properly"
        )
        return [], [msg], [msg], "failed"

    rc = int(getattr(proc, "returncode", 0))
    stderr_snippet = str(getattr(proc, "stderr", "") or "").strip().splitlines()
    if rc >= 2:
        detail = stderr_snippet[0] if stderr_snippet else f"exit code {rc}"
        msg = f"{py_tool_name} failed with exit code {rc} ({detail}); Python type check failed"
        return [], [msg], [msg], "failed"

    matched = parse_basedpyright_output(
        proc.stdout or "{}", repo_root, relevant_files, tool_name=py_tool_name
    )
    unedited_count = max(0, len(raw_diags) - len(matched))
    notes: list[str] = []
    if unedited_count > 0:
        notes.append(
            f"{py_tool_name} reported {unedited_count} diagnostic(s) in unedited files (excluded)"
        )
    has_errors = any(d["severity"] == "error" for d in matched)
    return matched, notes, [], ("errors_found" if has_errors else "passed")


def _run_ts_typecheck(
    repo_root: Path,
    ts_files: list[str],
    relevant_files: set[str],
    which_fn: Callable[[str], str | None],
    run_fn: Callable[..., Any],
) -> tuple[list[dict[str, Any]], list[str], list[str], str]:
    tsconfig = find_nearest_tsconfig(repo_root, ts_files)
    tsc_bin = (
        _resolve_tsc_binary(repo_root, tsconfig.parent, which_fn)
        if tsconfig is not None
        else which_fn("tsc")
    )
    if tsc_bin is None or tsconfig is None:
        return [], ["tsc or tsconfig.json unavailable; skipped TypeScript typecheck"], [], (
            "skipped"
        )

    try:
        proc = run_fn(
            _build_tool_cmd(tsc_bin, ["--noEmit", "--pretty", "false"]),
            cwd=str(tsconfig.parent),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        msg = f"tsc failed ({exc}); TypeScript type check did not run properly"
        return [], [msg], [msg], "failed"

    combined_out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    matched, parsed_file_count, unedited_count, config_errors = _analyze_tsc_output(
        combined_out, repo_root, tsconfig.parent, relevant_files
    )
    rc = int(getattr(proc, "returncode", 0))
    if config_errors:
        msg = f"tsc config/tool error ({config_errors[0]}); TypeScript type check failed"
        return [], [msg], [msg], "failed"
    if rc != 0 and parsed_file_count == 0:
        err_lines = [ln.strip() for ln in combined_out.splitlines() if ln.strip()]
        detail = err_lines[0] if err_lines else f"exit code {rc}"
        msg = f"tsc failed with exit code {rc} ({detail}); TypeScript type check failed"
        return [], [msg], [msg], "failed"

    notes: list[str] = []
    if unedited_count > 0:
        notes.append(
            f"tsc reported {unedited_count} diagnostic(s) in unedited files (excluded)"
        )
    has_errors = any(d["severity"] == "error" for d in matched)
    return matched, notes, [], ("errors_found" if has_errors else "passed")


def execute_cli_typecheck(
    repo_root: Path,
    relevant_files: set[str],
    *,
    enabled: bool = True,
    which_fn: Callable[[str], str | None],
    run_fn: Callable[..., Any],
) -> TypecheckResult:
    """Run optional read-only basedpyright/pyright and tsc on relevant files."""
    if not enabled:
        return TypecheckResult(diagnostics=(), notes=(), failures=(), status="skipped")

    diagnostics: list[dict[str, Any]] = []
    notes: list[str] = []
    failures: list[str] = []
    statuses: list[str] = []
    py_files = sorted(f for f in relevant_files if f.endswith(".py") and (repo_root / f).is_file())
    ts_files = sorted(
        f for f in relevant_files if f.endswith(TS_EXTENSIONS) and (repo_root / f).is_file()
    )

    if py_files:
        py_diags, py_notes, py_fails, py_status = _run_py_typecheck(
            repo_root, py_files, relevant_files, which_fn, run_fn
        )
        diagnostics.extend(py_diags)
        notes.extend(py_notes)
        failures.extend(py_fails)
        statuses.append(py_status)

    if ts_files:
        ts_diags, ts_notes, ts_fails, ts_status = _run_ts_typecheck(
            repo_root, ts_files, relevant_files, which_fn, run_fn
        )
        diagnostics.extend(ts_diags)
        notes.extend(ts_notes)
        failures.extend(ts_fails)
        statuses.append(ts_status)

    diagnostics.sort(key=lambda d: (d["file"], d["line"], d["tool"], d["message"]))
    return TypecheckResult(
        diagnostics=tuple(diagnostics),
        notes=tuple(notes),
        failures=tuple(failures),
        status=_combine_statuses(statuses),
    )
