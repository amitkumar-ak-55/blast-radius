"""Deadlock-safe git subprocess execution using temp files instead of Windows pipes."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

_ORIG_SUBPROCESS_RUN = subprocess.run


def _git_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env.setdefault("PYTHONUTF8", "1")
    if extra_env:
        env.update(extra_env)
    return env


def _kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=2.0)
    except (OSError, subprocess.SubprocessError):
        pass


def run_git_safe(
    git_args: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 15.0,
    text: bool = True,
    extra_env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[Any] | None:
    """Run ``git`` with temp-file stdout/stderr so Windows pipe grandchildren cannot hang."""
    if shutil.which("git") is None:
        return None
    cmd = ["git", "-c", "core.fsmonitor=false", "-c", "core.pager=cat", *git_args]
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        try:
            return subprocess.run(
                cmd,
                cwd=str(cwd) if cwd is not None else None,
                input=input_bytes,
                stdin=subprocess.DEVNULL if input_bytes is None else None,
                capture_output=True,
                text=text,
                timeout=timeout,
                check=False,
                env=_git_env(extra_env),
            )
        except (OSError, subprocess.SubprocessError):
            return None

    out_f = tempfile.TemporaryFile()
    err_f = tempfile.TemporaryFile()
    in_f = tempfile.TemporaryFile() if input_bytes is not None else None
    proc: subprocess.Popen[Any] | None = None
    try:
        if in_f is not None and input_bytes is not None:
            in_f.write(input_bytes)
            in_f.seek(0)
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            stdin=in_f if in_f is not None else subprocess.DEVNULL,
            stdout=out_f,
            stderr=err_f,
            env=_git_env(extra_env),
            **kwargs,
        )
        rc = proc.wait(timeout=timeout)
        out_f.seek(0)
        err_f.seek(0)
        raw_out = out_f.read()
        raw_err = err_f.read()
        if text:
            return subprocess.CompletedProcess(
                cmd,
                rc,
                raw_out.decode("utf-8", errors="replace"),
                raw_err.decode("utf-8", errors="replace"),
            )
        return subprocess.CompletedProcess(cmd, rc, raw_out, raw_err)
    except subprocess.TimeoutExpired:
        if proc is not None:
            _kill_process_tree(proc)
        return None
    except (OSError, subprocess.SubprocessError):
        if proc is not None and proc.poll() is None:
            _kill_process_tree(proc)
        return None
    finally:
        for fh in (out_f, err_f, in_f):
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
