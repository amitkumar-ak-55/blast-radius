"""Standalone Silent Stop Hook script for Arm B (Claude Code & Codex resume)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

MAX_MESSAGE_CHARS = 1350  # < 400 tokens


def _estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4) if text else 0


def _load_state(state_path: Path) -> dict[str, Any]:
    if state_path.is_file():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"retries": 0, "invocations": []}


def _save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, state_path)


def format_block_message(findings: list[dict[str, Any]]) -> str:
    """Format a concise <400-token actionable message listing broken call sites."""
    header = f"BlastRadius detected {len(findings)} broken call site(s):\n"
    footer = "\nFix all broken call sites before finishing."
    budget = MAX_MESSAGE_CHARS - len(header) - len(footer) - 40
    lines: list[str] = []
    used = 0
    for idx, item in enumerate(findings):
        file_p = str(item.get("file", "?"))
        line_no = item.get("line", 0)
        kind = str(item.get("kind", "contract"))
        reason = str(item.get("reason", "")).strip()
        if len(reason) > 120:
            reason = reason[:117] + "..."
        entry = f"- {file_p}:{line_no} [{kind}] {reason}\n"
        if used + len(entry) > budget:
            remaining = len(findings) - idx
            lines.append(f"- ... and {remaining} more broken site(s)\n")
            break
        lines.append(entry)
        used += len(entry)
    return header + "".join(lines) + footer


def evaluate_stop_hook(
    *,
    repo: Path,
    run_id: str,
    state_dir: Path,
    pilot_python: Path,
    max_retries: int = 3,
    output_format: str = "claude",
) -> tuple[int, str, dict[str, Any]]:
    """Run BlastRadius strict check, update hook state, and return (exit_code, stdout, record)."""
    state_path = state_dir / f"{run_id}_hook.json"
    state = _load_state(state_path)
    retries = int(state.get("retries", 0))
    attempt = retries + 1

    if attempt > max_retries:
        record: dict[str, Any] = {
            "attempt": attempt,
            "blocked": False,
            "confirmed_break": 0,
            "exit_code": 0,
            "latency_s": 0.0,
            "skipped_retry_cap": True,
        }
        state.setdefault("invocations", []).append(record)
        _save_state(state_path, state)
        return 0, "", record

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            str(pilot_python),
            "-m",
            "blastradius",
            "check",
            "--repo",
            str(repo),
            "--json",
            "--strict",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=120,
        check=False,
    )
    latency_s = round(time.perf_counter() - t0, 4)

    breaks: list[dict[str, Any]] = []
    overall_status = "unknown"
    try:
        payload = json.loads(proc.stdout)
        overall_status = str(payload.get("overall_status", "unknown"))
        findings = payload.get("findings", [])
        if isinstance(findings, list):
            breaks = [
                f for f in findings
                if isinstance(f, dict) and f.get("status") == "confirmed_break"
            ]
    except json.JSONDecodeError:
        pass

    if not breaks:
        record = {
            "attempt": attempt,
            "blocked": False,
            "confirmed_break": 0,
            "exit_code": proc.returncode,
            "latency_s": latency_s,
            "overall_status": overall_status,
            "skipped_retry_cap": False,
        }
        state.setdefault("invocations", []).append(record)
        _save_state(state_path, state)
        return 0, "", record

    msg = format_block_message(breaks) if breaks else (
        f"BlastRadius strict check failed ({overall_status}, exit={proc.returncode}). "
        "Fix all broken call sites before finishing."
    )
    state["retries"] = attempt
    record = {
        "attempt": attempt,
        "blocked": True,
        "confirmed_break": len(breaks),
        "exit_code": proc.returncode,
        "latency_s": latency_s,
        "message_tokens_est": _estimate_tokens(msg),
        "overall_status": overall_status,
        "skipped_retry_cap": False,
    }
    state.setdefault("invocations", []).append(record)
    _save_state(state_path, state)

    if output_format == "claude":
        return 0, json.dumps({"decision": "block", "reason": msg}, sort_keys=True), record
    return 2, msg, record


def _resolve_repo_from_stdin(repo_arg: str | None) -> Path:
    if repo_arg:
        return Path(repo_arg).resolve()
    if not sys.stdin.isatty():
        raw = sys.stdin.read().strip()
        if raw:
            try:
                data = json.loads(raw)
                cwd = data.get("cwd") or data.get("workspace")
                if isinstance(cwd, str) and cwd:
                    return Path(cwd).resolve()
            except json.JSONDecodeError:
                pass
    return Path.cwd().resolve()


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for the Silent Stop Hook."""
    parser = argparse.ArgumentParser(description="BlastRadius Silent Stop Hook")
    parser.add_argument("--repo", default=None)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument("--pilot-python", default=sys.executable)
    parser.add_argument("--format", choices=("claude", "raw"), default="claude")
    args = parser.parse_args(argv)

    repo = _resolve_repo_from_stdin(args.repo)
    exit_code, stdout_text, _ = evaluate_stop_hook(
        repo=repo,
        run_id=args.run_id,
        state_dir=Path(args.state_dir),
        pilot_python=Path(args.pilot_python),
        max_retries=args.max_retries,
        output_format=args.format,
    )
    if stdout_text:
        sys.stdout.write(stdout_text + "\n")
        sys.stdout.flush()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
