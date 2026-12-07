"""Provision and verify the private repository-local BlastRadius launcher."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

import blastradius
from blastradius.setup.plan import FileChange, make_change

RUNTIME_DIR = ".blastradius/runtime"
BIN_DIR = ".blastradius/bin"
RUNTIME_JSON = f"{RUNTIME_DIR}/runtime.json"
LAUNCHER_SCRIPT = f"{RUNTIME_DIR}/launcher.py"
POSIX_LAUNCHER = f"{BIN_DIR}/blastradius"
WINDOWS_LAUNCHER = f"{BIN_DIR}/blastradius.cmd"
EXPECTED_TOOLS: tuple[str, ...] = (
    "get_architecture_view",
    "get_blast_radius",
    "get_symbol_context",
    "trace_error",
    "verify_edit_impact",
)
EXPECTED_CORE_TOOLS: tuple[str, ...] = (
    "get_blast_radius",
    "verify_edit_impact",
)


def expected_tools_for_profile(profile: str = "full") -> tuple[str, ...]:
    """Return sorted expected MCP tool names for ``profile`` ('full' or 'core')."""
    return EXPECTED_CORE_TOOLS if profile == "core" else EXPECTED_TOOLS


@dataclass(frozen=True)
class HandshakeResult:
    """Outcome of a bounded MCP ``initialize`` + ``tools/list`` probe."""

    ok: bool
    tools: tuple[str, ...] = ()
    error: str = ""


_TRANSIENT_MARKERS: tuple[str, ...] = (
    "/uv/cache/",
    "/uv/archive-v",
    "/.cache/uv/",
    "/cache/uv/",
    "/uvx/",
    "/pipx/.cache/",
)


def is_transient_cache_path(raw_path: str | Path) -> bool:
    """Return True if raw_path points inside an ephemeral uv/uvx/pipx cache."""
    norm = str(raw_path).replace("\\", "/").lower()
    if any(marker in norm for marker in _TRANSIENT_MARKERS):
        return True
    parts = [part for part in norm.split("/") if part]
    return "uv" in parts and ("cache" in parts or "archive-v0" in parts)


def _search_paths() -> list[str]:
    paths: list[str] = []
    for raw in sys.path:
        if not raw:
            continue
        candidate = Path(raw).resolve()
        if candidate.is_dir() and not is_transient_cache_path(candidate):
            text = str(candidate)
            if text not in paths:
                paths.append(text)
    return paths


def _probe_durable_python(cand: str) -> list[str] | None:
    """Verify whether a durable Python interpreter already has blastradius installed."""
    if is_transient_cache_path(cand):
        return None
    try:
        proc = subprocess.run(
            [
                cand,
                "-c",
                "import json, sys, blastradius; print(json.dumps([p for p in sys.path if p]))",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        paths = json.loads(proc.stdout.strip())
    except json.JSONDecodeError:
        return None
    if not isinstance(paths, list):
        return None
    clean = [
        str(Path(p).resolve())
        for p in paths
        if isinstance(p, str) and not is_transient_cache_path(p)
    ]
    return clean


def resolve_durable_runtime() -> tuple[str, list[str]]:
    """Return a non-transient Python executable and sys.path, refusing ephemeral uvx caches."""
    pkg_dir = Path(blastradius.__file__).resolve()
    exe_transient = is_transient_cache_path(sys.executable)
    pkg_transient = is_transient_cache_path(pkg_dir)
    if not exe_transient and not pkg_transient:
        return sys.executable, _search_paths()

    seen: set[str] = set()
    candidates: list[str] = []
    for exe_name in ("blastradius", "python3", "python", "py"):
        hit = shutil.which(exe_name)
        if not hit:
            continue
        if exe_name == "blastradius":
            py_dir = Path(hit).resolve().parent
            for py_name in ("python.exe", "python3", "python"):
                py_cand = py_dir / py_name
                if py_cand.is_file():
                    hit = str(py_cand)
                    break
        resolved = str(Path(hit).resolve())
        if resolved not in seen and not is_transient_cache_path(resolved):
            seen.add(resolved)
            candidates.append(resolved)

    for cand in candidates:
        durable_paths = _probe_durable_python(cand)
        if durable_paths is not None:
            return cand, durable_paths

    bad = sys.executable if exe_transient else str(pkg_dir)
    raise ValueError(
        f"refusing to persist transient uv/uvx cache path ({bad}) into .blastradius/runtime/; "
        "install persistently with 'uv tool install blastradius-skill' or "
        "'pip install blastradius-skill' (or configure .mcp.json with uvx serve directly) "
        "before running 'blastradius init'"
    )


def _launcher_script_text(
    search_paths: list[str],
    *,
    profile: str = "full",
    output_profile: str = "full",
) -> str:
    encoded_paths = json.dumps(search_paths, indent=4)
    return f'''#!/usr/bin/env python3
"""Private BlastRadius launcher generated by ``blastradius init``.

Remove it with ``blastradius uninstall``. It only adds the interpreter paths
captured during onboarding and then delegates to the normal CLI.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SEARCH_PATHS = {encoded_paths}


def main() -> int:
    """Run the BlastRadius CLI with the supplied arguments."""
    os.environ["BLASTRADIUS_REPO_ROOT"] = str(_REPO_ROOT)
    os.environ.setdefault("BLASTRADIUS_PROFILE", {profile!r})
    os.environ.setdefault("BLASTRADIUS_OUTPUT_PROFILE", {output_profile!r})
    for entry in reversed(_SEARCH_PATHS):
        if entry and entry not in sys.path:
            sys.path.insert(0, entry)
    from blastradius.cli import main as cli_main

    return cli_main(sys.argv[1:] or ["serve"])


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _posix_wrapper(python: str, launcher: Path) -> str:
    return (
        "#!/bin/sh\n"
        "# Generated by BlastRadius. Remove with: blastradius uninstall\n"
        f"exec {shlex.quote(python)} {shlex.quote(str(launcher))} \"$@\"\n"
    )


def _windows_wrapper(python: str, launcher: Path) -> str:
    return (
        "@echo off\r\n"
        "rem Generated by BlastRadius. Remove with: blastradius uninstall\r\n"
        f'"{python}" "{launcher}" %*\r\n'
    )


def _runtime_json_text(
    repo_root: Path,
    package_version: str,
    *,
    python_exe: str,
    search_paths: list[str],
    profile: str = "full",
    output_profile: str = "full",
) -> str:
    payload = {
        "args": ["serve"],
        "command": launcher_command(repo_root)[0],
        "output_profile": output_profile,
        "package_version": package_version,
        "profile": profile,
        "python": python_exe,
        "schema": 1,
        "search_paths": search_paths,
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def launcher_rel() -> str:
    """Return the private launcher path for the current platform."""
    return WINDOWS_LAUNCHER if os.name == "nt" else POSIX_LAUNCHER


def launcher_command(repo_root: Path) -> tuple[str, ...]:
    """Return the platform-specific private launcher command (without ``serve``)."""
    return (str((repo_root / Path(launcher_rel())).resolve()),)


def runtime_changes(
    repo_root: Path,
    package_version: str,
    *,
    profile: str = "full",
    output_profile: str = "full",
) -> tuple[FileChange, ...]:
    """Return the launcher/runtime files owned by BlastRadius onboarding."""
    python, search_paths = resolve_durable_runtime()
    launcher = (repo_root / Path(LAUNCHER_SCRIPT)).resolve()
    texts = {
        RUNTIME_JSON: (
            _runtime_json_text(
                repo_root,
                package_version,
                python_exe=python,
                search_paths=search_paths,
                profile=profile,
                output_profile=output_profile,
            ),
            "private runtime descriptor",
        ),
        LAUNCHER_SCRIPT: (
            _launcher_script_text(
                search_paths, profile=profile, output_profile=output_profile
            ),
            "private runtime launcher",
        ),
    }
    if os.name == "nt":
        texts[WINDOWS_LAUNCHER] = (_windows_wrapper(python, launcher), "Windows launcher wrapper")
    else:
        texts[POSIX_LAUNCHER] = (_posix_wrapper(python, launcher), "POSIX launcher wrapper")
    return tuple(
        make_change(
            repo_root,
            rel,
            text,
            operation="whole_file",
            owner="runtime",
            description=description,
        )
        for rel, (text, description) in texts.items()
    )


def ensure_launcher_permissions(repo_root: Path) -> None:
    """Mark the POSIX wrapper executable when the platform supports it."""
    if os.name == "nt":
        return
    wrapper = repo_root / Path(POSIX_LAUNCHER)
    if wrapper.is_file():
        wrapper.chmod(0o755)


def read_runtime(repo_root: Path) -> dict[str, Any] | None:
    """Read the private runtime descriptor, returning None when missing/invalid."""
    path = repo_root / Path(RUNTIME_JSON)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def _initialize_request() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "blastradius-doctor", "version": "1.0.0"},
        },
    }


def _launch_argv(command: tuple[str, ...]) -> list[str]:
    argv = list(command)
    if os.name == "nt" and argv and argv[0].lower().endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", *argv, "serve"]
    return [*argv, "serve"]


def _send(stream: IO[str], message: dict[str, Any]) -> None:
    stream.write(json.dumps(message) + "\n")
    stream.flush()


def _read_response(stream: IO[str], *, expected_id: int) -> tuple[dict[str, Any] | None, str]:
    while True:
        line = stream.readline()
        if not line:
            return None, f"missing response for request {expected_id}"
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            return None, f"non-JSON output on MCP stdout: {line[:160]!r}"
        if isinstance(message, dict) and message.get("id") == expected_id:
            return message, ""


def run_stdio_handshake(
    command: tuple[str, ...],
    repo_root: Path,
    *,
    timeout: float = 10.0,
    expected_tools: tuple[str, ...] | None = None,
) -> HandshakeResult:
    """Run a bounded MCP stdio handshake and verify the profile's expected tools."""
    if not command:
        return HandshakeResult(ok=False, error="launcher command is empty")
    env = dict(os.environ)
    env["BLASTRADIUS_REPO_ROOT"] = str(repo_root)
    try:
        proc = subprocess.Popen(
            _launch_argv(command),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
    except OSError as exc:
        return HandshakeResult(ok=False, error=f"cannot launch MCP server: {exc}")

    assert proc.stdin is not None and proc.stdout is not None
    timed_out = threading.Event()

    def _kill() -> None:
        timed_out.set()
        proc.kill()

    timer = threading.Timer(max(timeout, 1.0), _kill)
    timer.start()
    try:
        _send(proc.stdin, _initialize_request())
        initialized, error = _read_response(proc.stdout, expected_id=1)
        if initialized is None:
            if timed_out.is_set():
                error = f"handshake timed out after {timeout:g}s"
            return HandshakeResult(ok=False, error=error)
        _send(proc.stdin, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        _send(proc.stdin, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        listed, error = _read_response(proc.stdout, expected_id=2)
        if listed is None:
            if timed_out.is_set():
                error = f"handshake timed out after {timeout:g}s"
            return HandshakeResult(ok=False, error=error)
        proc.stdin.close()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            return HandshakeResult(ok=False, error="MCP server did not exit after stdin closed")
    except (BrokenPipeError, OSError) as exc:
        return HandshakeResult(ok=False, error=f"MCP stdio failed: {exc}")
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass

    if proc.returncode != 0:
        detail = (proc.stderr.read() if proc.stderr is not None else "").strip().splitlines()
        tail = detail[-1] if detail else "no stderr"
        return HandshakeResult(
            ok=False,
            error=f"MCP server exited with {proc.returncode}: {tail}",
        )

    tools_raw = listed.get("result", {}).get("tools", [])
    tools = tuple(
        sorted(str(tool.get("name", "")) for tool in tools_raw if isinstance(tool, dict))
    )
    if expected_tools is None:
        rt = read_runtime(repo_root) or {}
        expected = expected_tools_for_profile(str(rt.get("profile", "full")))
    else:
        expected = expected_tools
    if tools != expected:
        return HandshakeResult(
            ok=False,
            tools=tools,
            error=f"unexpected tool surface: {list(tools)}",
        )
    return HandshakeResult(ok=True, tools=tools)


def verify_launcher(repo_root: Path, *, timeout: float = 10.0) -> HandshakeResult:
    """Verify the private launcher command against a bounded MCP handshake."""
    rt = read_runtime(repo_root) or {}
    expected = expected_tools_for_profile(str(rt.get("profile", "full")))
    return run_stdio_handshake(
        launcher_command(repo_root),
        repo_root,
        timeout=timeout,
        expected_tools=expected,
    )
