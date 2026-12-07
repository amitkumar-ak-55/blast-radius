"""Optional read-only CLI typechecker runner for verify_edit_impact."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from blastradius.blast import resolve_contained_path
from blastradius.indexer import TS_EXTENSIONS
from blastradius.ts_project_scope import resolve_ts_projects_for_files

_TSC_DIAG_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),\d+\):\s*(?P<severity>error|warning)\s+"
    r"(?P<code>TS\d+):\s*(?P<message>.+)$"
)
_TSC_NO_FILE_RE = re.compile(
    r"^(?P<severity>error|warning)\s+(?P<code>TS\d+):\s*(?P<message>.+)$"
)
_MAX_TS_PROJECTS = 3
_STATUS_PRECEDENCE = {"failed": 0, "errors_found": 1, "skipped": 2, "passed": 3}


@dataclass(frozen=True)
class TypecheckResult:
    """Checker results with scope and errors outside the predicted files."""

    diagnostics: tuple[dict[str, Any], ...]
    notes: tuple[str, ...]
    failures: tuple[str, ...]
    status: str
    checked_scope: tuple[dict[str, Any], ...]
    skipped_scope: tuple[dict[str, Any], ...]
    outside_prediction_errors: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class _Check:
    status: str
    exit_code: int | None
    diagnostics: tuple[dict[str, Any], ...] = ()
    failure: str = ""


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


def _pyright_diagnostics(raw_stdout: str, root: Path, tool: str) -> list[dict[str, Any]]:
    payload = json.loads(raw_stdout)
    rows = payload.get("generalDiagnostics") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("invalid generalDiagnostics list")
    diagnostics: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid diagnostic entry")
        file, severity, message = row.get("file", ""), row.get("severity"), row.get("message")
        if not isinstance(file, str) or not isinstance(message, str):
            raise ValueError("invalid diagnostic file or message")
        if severity not in ("error", "warning", "information"):
            raise ValueError("invalid diagnostic severity")
        bounds = row.get("range", {})
        start = bounds.get("start") if isinstance(bounds, dict) else None
        line = start.get("line") if isinstance(start, dict) else None
        if file and (type(line) is not int or line < 0):
            raise ValueError("invalid diagnostic line")
        diagnostics.append({
            "file": contain_rel(file, root) if file else None,
            "line": line + 1 if type(line) is int else None,
            "message": message.strip(),
            "severity": severity,
            "tool": tool,
            "code": str(row.get("rule") or ""),
        })
    return diagnostics


def _tsc_diagnostics(
    raw_output: str, root: Path, project_dir: Path
) -> tuple[list[dict[str, Any]], str]:
    diagnostics: list[dict[str, Any]] = []
    problem = ""
    continuation = False
    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _TSC_DIAG_RE.match(line) or _TSC_NO_FILE_RE.match(line)
        if match is None:
            if not (continuation and raw_line[0].isspace()):
                problem = problem or f"unrecognized output ({line[:160]})"
                continuation = False
            continue
        continuation = True
        row = match.groupdict()
        file, code = row.get("file", ""), row["code"]
        message = row["message"].strip()
        base = Path(file.replace("\\", "/")).name.lower()
        if code.startswith("TS5") or code == "TS18003" or (
            base.startswith("tsconfig") and base.endswith(".json")
        ):
            problem = f"config/tool error ({code}: {message})"
            continue
        diagnostics.append({
            "file": contain_rel(file, root, project_dir) if file else None,
            "line": int(row["line"]) if "line" in row else None,
            "message": f"{code}: {message}",
            "severity": row["severity"],
            "tool": "tsc",
            "code": code,
        })
    return diagnostics, problem


def _focused_diag(diag: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in diag.items() if key != "code"}


def parse_basedpyright_output(
    raw_stdout: str, repo_root: Path, relevant_files: set[str], *, tool_name: str = "basedpyright"
) -> list[dict[str, Any]]:
    """Return relevant diagnostics from Pyright-compatible JSON."""
    return [
        _focused_diag(diag) for diag in _pyright_diagnostics(raw_stdout, repo_root, tool_name)
        if diag["file"] in relevant_files
    ]


def parse_tsc_output(
    raw_output: str, repo_root: Path, tsconfig_dir: Path, relevant_files: set[str]
) -> list[dict[str, Any]]:
    """Return relevant diagnostics from tsc's plain text output."""
    diagnostics, _ = _tsc_diagnostics(raw_output, repo_root, tsconfig_dir)
    return [_focused_diag(diag) for diag in diagnostics if diag["file"] in relevant_files]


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


def _run_check(
    tool: str,
    command: list[str],
    repo_root: Path,
    cwd: Path,
    run_fn: Callable[..., Any],
) -> _Check:
    is_tsc = tool == "tsc"
    try:
        proc = run_fn(
            command, cwd=str(cwd), stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=20 if is_tsc else 15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _Check("failed", None, failure=f"{tool} failed ({exc})")

    rc = proc.returncode
    stdout, stderr = proc.stdout or "", proc.stderr or ""
    if rc not in ((0, 1, 2) if is_tsc else (0, 1)):
        return _Check("failed", rc, failure=f"{tool} failed with exit code {rc}")

    problem = ""
    if is_tsc:
        diagnostics, problem = _tsc_diagnostics(stdout + "\n" + stderr, repo_root, cwd)
    else:
        try:
            diagnostics = _pyright_diagnostics(stdout, repo_root, tool)
        except ValueError as exc:
            return _Check("failed", rc, failure=f"{tool} returned malformed output ({exc})")

    has_errors = any(diag["severity"] == "error" for diag in diagnostics)
    if problem or (rc != 0 and not has_errors):
        detail = f" ({problem})" if problem else ""
        return _Check("failed", rc, tuple(diagnostics), f"{tool} exit code {rc}{detail}")
    return _Check("errors_found" if has_errors else "passed", rc, tuple(diagnostics))


def execute_cli_typecheck(
    repo_root: Path,
    relevant_files: set[str],
    *,
    enabled: bool = True,
    which_fn: Callable[[str], str | None],
    run_fn: Callable[..., Any],
) -> TypecheckResult:
    """Check relevant Python files and up to three nearest TypeScript projects."""
    repo_root = repo_root.resolve()
    checked: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    notes: list[str] = []
    failures: list[str] = []
    statuses: list[str] = []

    def skip(language: str, paths: list[str], reason: str) -> None:
        skipped.append({"language": language, "paths": paths, "reason": reason})
        label = "Python" if language == "python" else "TypeScript"
        notes.append(f"{reason}; skipped {label} typecheck for {', '.join(paths)}")
        statuses.append("skipped")

    def check(tool: str, paths: list[str], command: list[str], cwd: Path) -> None:
        outcome = _run_check(tool, command, repo_root, cwd, run_fn)
        checked.append({
            "tool": tool, "paths": paths, "exit_code": outcome.exit_code, "status": outcome.status,
        })
        statuses.append(outcome.status)
        if outcome.failure:
            notes.append(outcome.failure)
            failures.append(outcome.failure)
        diagnostics.extend(outcome.diagnostics)

    py_files: list[str] = []
    project_files: dict[Path, list[str]] = {}
    ts_target_files: list[str] = []
    for file in sorted(relevant_files):
        if not file.endswith((".py", *TS_EXTENSIONS)):
            continue
        language = "python" if file.endswith(".py") else "typescript"
        if not enabled:
            skip(language, [file], "Typechecking disabled")
        elif contain_rel(file, repo_root) is None or not (repo_root / file).is_file():
            skip(language, [file], "File unavailable")
        elif language == "python":
            py_files.append(file)
        else:
            ts_target_files.append(file)

    ts_scope = resolve_ts_projects_for_files(repo_root, ts_target_files)
    per_file = dict(
        cast(Iterable[tuple[str, tuple[str, ...]]], ts_scope.get("per_file") or ())
    )
    for warning in cast(Iterable[str], ts_scope.get("warnings") or ()):
        notes.append(warning)
    for file, leaves in per_file.items():
        if not leaves:
            skip("typescript", [file], "scope_unverified")
            continue
        # Execute every owning leaf config, never a 0-file solution config.
        for leaf in leaves:
            project_files.setdefault(repo_root / leaf, []).append(file)

    if py_files:
        tool, binary = _resolve_py_binary(repo_root, which_fn)
        if binary is None:
            skip("python", py_files, "basedpyright/pyright unavailable")
        else:
            check(tool, py_files, _build_tool_cmd(binary, ["--outputjson", *py_files]), repo_root)

    for index, (config, _) in enumerate(
        sorted(project_files.items(), key=lambda kv: kv[0].as_posix())
    ):
        path = config.relative_to(repo_root).as_posix()
        if index >= _MAX_TS_PROJECTS:
            skip("typescript", [path], f"Project limit ({_MAX_TS_PROJECTS}) reached")
        elif contain_rel(path, repo_root) is None:
            reason = f"tsconfig.json resolves outside the repository: {path}"
            skip("typescript", [path], reason)
            failures.append(reason)
            statuses.append("failed")
        elif (binary := _resolve_tsc_binary(repo_root, config.parent, which_fn)) is None:
            skip("typescript", [path], "tsc unavailable")
        else:
            args = ["--project", config.name, "--noEmit", "--pretty", "false"]
            check("tsc", [path], _build_tool_cmd(binary, args), config.parent)

    diagnostics.sort(key=lambda d: (d["file"] or "", d["line"] or 0, d["tool"], d["message"]))
    focused = tuple(_focused_diag(d) for d in diagnostics if d["file"] in relevant_files)
    outside = [d for d in diagnostics if d["file"] not in relevant_files]
    if outside:
        notes.append(f"{len(outside)} diagnostic(s) outside predicted or edited files")
    outside_errors = tuple(
        {**d, "message": d["message"].removeprefix(f"{d['code']}: ")[:200]}
        for d in outside if d["severity"] == "error"
    )
    return TypecheckResult(
        diagnostics=focused,
        notes=tuple(notes),
        failures=tuple(failures),
        status=min(statuses, key=_STATUS_PRECEDENCE.__getitem__, default="skipped"),
        checked_scope=tuple(checked),
        skipped_scope=tuple(skipped),
        outside_prediction_errors=outside_errors,
    )
