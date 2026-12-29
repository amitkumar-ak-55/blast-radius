"""Gemini CLI adapter for Plain, Silent Stop Hook (resume loop), and Core MCP arms."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

from .proc_utils import run_command_with_tree_kill
from .stop_hook import evaluate_stop_hook

_WEB_EXCLUDE = ["google_web_search", "web_fetch"]


def resolve_gemini_exe() -> str:
    """Resolve the gemini CLI executable on PATH."""
    exe = shutil.which("gemini")
    if not exe:
        raise FileNotFoundError("Gemini CLI ('gemini') not found on PATH")
    return exe


def wrap_windows_cmd(exe: str, args: list[str]) -> list[str]:
    """Wrap .cmd/.bat shims via cmd.exe /c on Windows."""
    if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/c", exe, *args]
    return [exe, *args]


def _git_exclude_gemini(run_dir: Path) -> None:
    exclude_file = run_dir / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8") if exclude_file.is_file() else ""
    if ".gemini/" not in existing:
        sep = "\n" if existing and not existing.endswith("\n") else ""
        exclude_file.write_text(existing + sep + ".gemini/\n", encoding="utf-8")


def write_gemini_settings(run_dir: Path, *, arm: str, pilot_python: Path) -> Path:
    """Write isolated workspace .gemini/settings.json and git-exclude .gemini/."""
    _git_exclude_gemini(run_dir)
    settings: dict[str, Any] = {
        "excludeTools": _WEB_EXCLUDE,
        "tools": {"exclude": _WEB_EXCLUDE},
    }
    if arm == "mcp":
        settings["mcpServers"] = {
            "blastradius": {
                "command": str(pilot_python),
                "args": [
                    "-m",
                    "blastradius",
                    "serve",
                    "--profile",
                    "core",
                    "--output-profile",
                    "compact",
                ],
                "env": {
                    "BLASTRADIUS_REPO_ROOT": str(run_dir),
                    "PYTHONUTF8": "1",
                },
            }
        }
    cfg_path = run_dir / ".gemini" / "settings.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def build_gemini_exec_cmd(
    *,
    exe: str,
    arm: str,
    model: str,
    prompt: str,
) -> list[str]:
    """Build headless Gemini CLI command for initial execution."""
    allowed_mcp = "blastradius" if arm == "mcp" else "__none__"
    args = [
        "-m",
        model,
        "--output-format",
        "stream-json",
        "--approval-mode",
        "yolo",
        "--skip-trust",
        "--allowed-mcp-server-names",
        allowed_mcp,
        "-p",
        prompt,
    ]
    return wrap_windows_cmd(exe, args)


def build_gemini_resume_cmd(
    *,
    exe: str,
    arm: str,
    model: str,
    session_id: str | None,
    hook_msg: str,
) -> list[str]:
    """Build headless Gemini CLI resume command for Arm B hook loop."""
    allowed_mcp = "blastradius" if arm == "mcp" else "__none__"
    target = session_id if session_id else "latest"
    safe_prompt = " ".join(hook_msg.splitlines())
    args = [
        "-m",
        model,
        "--resume",
        target,
        "--output-format",
        "stream-json",
        "--approval-mode",
        "yolo",
        "--skip-trust",
        "--allowed-mcp-server-names",
        allowed_mcp,
        "-p",
        safe_prompt,
    ]
    return wrap_windows_cmd(exe, args)


def extract_gemini_session_id(stdout_text: str) -> str | None:
    """Extract session_id from Gemini stream-json init/result events."""
    for line in stdout_text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            sid = event.get("session_id")
            if isinstance(sid, str) and sid:
                return sid
    return None


def run_gemini(
    *,
    run_dir: Path,
    run_id: str,
    arm: str,
    prompt: str,
    model: str,
    timeout_s: int,
    max_hook_retries: int,
    state_dir: Path,
    pilot_python: Path,
) -> tuple[int, str, str]:
    """Execute Gemini CLI in headless mode with optional Arm B hook resume loop."""
    import time

    exe = resolve_gemini_exe()
    write_gemini_settings(run_dir, arm=arm, pilot_python=pilot_python)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    cmd = build_gemini_exec_cmd(exe=exe, arm=arm, model=model, prompt=prompt)
    t_start = time.perf_counter()
    res = run_command_with_tree_kill(cmd, cwd=run_dir, env=env, timeout_s=timeout_s)
    all_stdout = [res.stdout]
    all_stderr = [res.stderr]
    last_rc = res.returncode
    session_id = extract_gemini_session_id(res.stdout)

    if arm == "hook" and not res.timed_out:
        for _ in range(max_hook_retries):
            remaining = max(30, int(timeout_s - (time.perf_counter() - t_start)))
            hook_rc, hook_msg, _ = evaluate_stop_hook(
                repo=run_dir,
                run_id=run_id,
                state_dir=state_dir,
                pilot_python=pilot_python,
                max_retries=max_hook_retries,
                output_format="raw",
            )
            if hook_rc == 0 or not hook_msg:
                break
            rcmd = build_gemini_resume_cmd(
                exe=exe,
                arm=arm,
                model=model,
                session_id=session_id,
                hook_msg=hook_msg,
            )
            rres = run_command_with_tree_kill(rcmd, cwd=run_dir, env=env, timeout_s=remaining)
            all_stdout.append(rres.stdout)
            all_stderr.append(rres.stderr)
            last_rc = rres.returncode
            if rres.timed_out:
                break

    return last_rc, "\n".join(all_stdout), "\n".join(all_stderr)
