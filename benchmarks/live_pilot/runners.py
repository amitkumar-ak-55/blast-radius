"""Agent CLI adapters for Plain, Silent Stop Hook, and Core MCP arms."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .gemini_runner import run_gemini
from .gps_setup import codex_gps_flags
from .manifest import TASKS
from .openrouter_guard import codex_openrouter_flags
from .oracle import grade_run
from .proc_utils import run_command_with_tree_kill
from .stop_hook import evaluate_stop_hook
from .transcript_parser import parse_transcript
from .workspace_pool import archive_git_artifacts, create_run_workspace, safe_rmtree


def _git_exclude_claude(run_dir: Path) -> None:
    exclude_file = run_dir / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8") if exclude_file.is_file() else ""
    if ".claude/" not in existing:
        sep = "\n" if existing and not existing.endswith("\n") else ""
        exclude_file.write_text(existing + sep + ".claude/\n", encoding="utf-8")


def _write_claude_hook_config(
    run_dir: Path,
    *,
    run_id: str,
    state_dir: Path,
    pilot_python: Path,
    max_hook_retries: int,
) -> None:
    _git_exclude_claude(run_dir)
    stop_script = Path(__file__).resolve().parent / "stop_hook.py"
    cmd = (
        f'"{pilot_python}" "{stop_script}" '
        f'--repo "{run_dir}" --run-id "{run_id}" '
        f'--state-dir "{state_dir}" --max-retries {max_hook_retries} '
        f'--pilot-python "{pilot_python}" --format claude'
    )
    settings = {
        "hooks": {
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": cmd,
                            "timeout": 180,
                        }
                    ]
                }
            ]
        }
    }
    cfg_path = run_dir / ".claude" / "settings.local.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")


def _write_mcp_config(state_dir: Path, run_id: str, pilot_python: Path, run_dir: Path) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = state_dir / f"{run_id}_mcp.json"
    payload = {
        "mcpServers": {
            "blastradius": {
                "command": str(pilot_python),
                "args": ["-m", "blastradius", "serve", "--profile", "core",
                         "--output-profile", "compact"],
                "env": {"BLASTRADIUS_REPO_ROOT": str(run_dir), "PYTHONUTF8": "1"},
            }
        }
    }
    cfg_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def _check_leftover_sessions(run_dir: Path) -> int:
    br_dir = run_dir / ".blastradius"
    if not br_dir.is_dir():
        return 0
    sessions_dir = br_dir / "sessions"
    if sessions_dir.is_dir():
        return sum(1 for p in sessions_dir.rglob("*") if p.is_file())
    return sum(1 for p in br_dir.glob("*session*.json") if p.is_file())


def _run_aux_diagnostic(pilot_python: Path, run_dir: Path) -> dict[str, Any]:
    if not (run_dir / ".blastradius").exists():
        return {"skipped": True, "reason": "no_warm_cache"}
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    try:
        proc = subprocess.run(
            [str(pilot_python), "-m", "blastradius", "check", "--repo", str(run_dir), "--json"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=env, timeout=120, check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"skipped": True, "error": type(exc).__name__}
    try:
        return dict(json.loads(proc.stdout))
    except (json.JSONDecodeError, TypeError):
        return {"exit_code": proc.returncode, "raw_error": proc.stderr[:400]}


def _run_claude(
    *,
    run_dir: Path,
    prompt: str,
    model: str,
    max_turns: int,
    timeout_s: int,
    mcp_config: Path | None,
) -> tuple[int, str, str]:
    exe = shutil.which("claude")
    if not exe:
        raise FileNotFoundError("Claude Code CLI ('claude') not found on PATH")
    cmd = [
        exe, "--print", "--output-format", "stream-json", "--verbose",
        "--max-turns", str(max_turns), "--model", model,
        "--disallowedTools", "WebSearch,WebFetch", "--permission-mode", "acceptEdits",
    ]
    if mcp_config is not None:
        cmd.extend(["--mcp-config", str(mcp_config), "--strict-mcp-config"])
    cmd.append(prompt)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    res = run_command_with_tree_kill(cmd, cwd=run_dir, env=env, timeout_s=timeout_s)
    return res.returncode, res.stdout, res.stderr


def _extract_codex_thread_id(stdout_text: str) -> str | None:
    for line in stdout_text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "thread.started":
            tid = event.get("thread_id")
            if isinstance(tid, str) and tid:
                return tid
    return None


def _build_codex_exec_cmd(
    *, exe: str, arm: str, model: str, prompt: str, pilot_python: Path,
    run_dir: Path, provider: str = "default", reasoning_effort: str | None = None,
    trace_path: Path | None = None,
) -> list[str]:
    mcp_flags: list[str] = []
    if arm == "gps":
        mcp_flags = codex_gps_flags(run_dir, pilot_python, trace_path=trace_path)
    elif arm == "mcp":
        root_posix = str(run_dir).replace(chr(92), "/")
        py_posix = str(pilot_python).replace(chr(92), "/")
        mcp_flags = [
            "-c", f'mcp_servers.blastradius.command="{py_posix}"',
            "-c", 'mcp_servers.blastradius.args=["-m","blastradius","serve",'
            '"--profile","core","--output-profile","compact"]',
            "-c", f'mcp_servers.blastradius.env.BLASTRADIUS_REPO_ROOT="{root_posix}"',
        ]
    prov_flags = codex_openrouter_flags() if provider == "openrouter" else []
    eff_flags = ["-c", f'model_reasoning_effort="{reasoning_effort}"'] if reasoning_effort else []
    return [
        exe, "exec", "--json", "-s", "workspace-write",
        "-c", 'approval_policy="never"', "--web-search", "disabled", "--trust",
        "--model", model, *eff_flags, *prov_flags, *mcp_flags, prompt,
    ]


def _build_codex_resume_cmd(
    *, exe: str, model: str, thread_id: str | None, hook_msg: str,
    provider: str = "default", reasoning_effort: str | None = None,
) -> list[str]:
    target = thread_id if thread_id else "--last"
    prov_flags = codex_openrouter_flags() if provider == "openrouter" else []
    eff_flags = ["-c", f'model_reasoning_effort="{reasoning_effort}"'] if reasoning_effort else []
    return [
        exe, "exec", "resume", "--json", "--web-search", "disabled",
        "-c", 'approval_policy="never"', "-c", 'sandbox_mode="workspace-write"',
        "--model", model, *eff_flags, *prov_flags, target, hook_msg,
    ]


def _run_codex(
    *, run_dir: Path, run_id: str, arm: str, prompt: str, model: str,
    timeout_s: int, max_hook_retries: int, state_dir: Path,
    pilot_python: Path, provider: str = "default",
    reasoning_effort: str | None = None, trace_path: Path | None = None,
) -> tuple[int, str, str]:
    exe = shutil.which("codex")
    if not exe:
        raise FileNotFoundError("Codex CLI ('codex') not found on PATH")
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    cmd = _build_codex_exec_cmd(
        exe=exe, arm=arm, model=model, prompt=prompt, pilot_python=pilot_python,
        run_dir=run_dir, provider=provider, reasoning_effort=reasoning_effort,
        trace_path=trace_path,
    )
    t_start = time.perf_counter()
    res = run_command_with_tree_kill(cmd, cwd=run_dir, env=env, timeout_s=timeout_s)
    all_stdout, all_stderr, last_rc = [res.stdout], [res.stderr], res.returncode
    thread_id = _extract_codex_thread_id(res.stdout)
    if arm in ("hook", "gps") and not res.timed_out:
        for _ in range(max_hook_retries):
            remaining = max(30, int(timeout_s - (time.perf_counter() - t_start)))
            hook_rc, hook_msg, _ = evaluate_stop_hook(
                repo=run_dir, run_id=run_id, state_dir=state_dir,
                pilot_python=pilot_python, max_retries=max_hook_retries, output_format="raw",
            )
            if hook_rc == 0 or not hook_msg:
                break
            rcmd = _build_codex_resume_cmd(
                exe=exe, model=model, thread_id=thread_id, hook_msg=hook_msg,
                provider=provider, reasoning_effort=reasoning_effort,
            )
            rres = run_command_with_tree_kill(rcmd, cwd=run_dir, env=env, timeout_s=remaining)
            all_stdout.append(rres.stdout)
            all_stderr.append(rres.stderr)
            last_rc = rres.returncode
            if rres.timed_out:
                break
    return last_rc, "\n".join(all_stdout), "\n".join(all_stderr)


def execute_single_run(
    *,
    pilot_root: Path,
    pilot_python: Path,
    out_dir: Path,
    run_id: str,
    task_id: str,
    arm: str,
    agent: str,
    model: str,
    max_turns: int,
    timeout_s: int,
    max_hook_retries: int,
    provider: str = "default",
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """Execute one isolated sequential agent run, grade it, archive it, and clean up."""
    spec = TASKS[task_id]
    state_dir = pilot_root / "state"
    archive_dir = out_dir / "runs" / run_id
    run_dir = create_run_workspace(pilot_root, run_id, arm)
    mcp_cfg: Path | None = None
    hook_state = state_dir / f"{run_id}_hook.json"
    hook_state.unlink(missing_ok=True)
    t0 = time.perf_counter()
    exit_code = -1
    stdout_text = ""
    stderr_text = ""
    error_msg: str | None = None

    try:
        if arm == "hook" and agent == "claude":
            _write_claude_hook_config(
                run_dir,
                run_id=run_id,
                state_dir=state_dir,
                pilot_python=pilot_python,
                max_hook_retries=max_hook_retries,
            )
        elif arm == "mcp" and agent == "claude":
            mcp_cfg = _write_mcp_config(state_dir, run_id, pilot_python, run_dir)

        elif agent == "claude":
            exit_code, stdout_text, stderr_text = _run_claude(
                run_dir=run_dir, prompt=spec.prompt, model=model,
                max_turns=max_turns, timeout_s=timeout_s, mcp_config=mcp_cfg,
            )
        elif agent == "codex":
            trace_p = (archive_dir / "mcp_trace.jsonl").resolve() if arm == "gps" else None
            exit_code, stdout_text, stderr_text = _run_codex(
                run_dir=run_dir, run_id=run_id, arm=arm, prompt=spec.prompt, model=model,
                timeout_s=timeout_s, max_hook_retries=max_hook_retries, state_dir=state_dir,
                pilot_python=pilot_python, provider=provider, reasoning_effort=reasoning_effort,
                trace_path=trace_p,
            )
        elif agent == "gemini":
            exit_code, stdout_text, stderr_text = run_gemini(
                run_dir=run_dir, run_id=run_id, arm=arm, prompt=spec.prompt, model=model,
                timeout_s=timeout_s, max_hook_retries=max_hook_retries,
                state_dir=state_dir, pilot_python=pilot_python,
            )
        else:
            raise ValueError(f"Unsupported agent {agent!r}")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        error_msg = str(exc)
    finally:
        total_wall_s = round(time.perf_counter() - t0, 4)
        git_meta = archive_git_artifacts(run_dir, archive_dir)
        (archive_dir / "transcript.jsonl").write_text(stdout_text, encoding="utf-8")
        (archive_dir / "stderr.log").write_text(stderr_text, encoding="utf-8")
        grade = grade_run(run_dir, task_id, modified_files=git_meta["modified_files"])
        leftover_sessions = _check_leftover_sessions(run_dir) if arm == "mcp" else 0
        aux_diag = _run_aux_diagnostic(pilot_python, run_dir)
        parsed = parse_transcript(
            stdout_text,
            hook_state_path=hook_state if arm in ("hook", "gps") else None,
            total_wall_s=total_wall_s,
        )
        safe_rmtree(run_dir)

    hook_mech = (
        ("native_stop_hook" if agent == "claude" else "resume_loop")
        if arm in ("hook", "gps")
        else "none"
    )
    record: dict[str, Any] = {
        "run_id": run_id,
        "task_id": task_id,
        "arm": arm,
        "agent": agent,
        "model": model,
        "exit_code": exit_code,
        "error": error_msg,
        "hook_mechanism": hook_mech,
        "leftover_mcp_sessions": leftover_sessions,
        "diff_bytes": git_meta["diff_bytes"],
        "modified_files": git_meta["modified_files"],
        **grade,
        **parsed,
        "auxiliary_blastradius_diagnostic": aux_diag,
    }
    (archive_dir / "metrics.json").write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return record
