"""Health checks for packaged resources, configs, launcher, and MCP stdio."""

from __future__ import annotations

import importlib
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from blastradius import __version__
from blastradius.cache import _CACHE_DIR_NAME
from blastradius.setup.adapters import ADAPTERS, config_state
from blastradius.setup.manifest import (
    MANIFEST_REL,
    manifest_is_intact,
    manifest_status,
    owned_fragment_present,
)
from blastradius.setup.resources import missing_resources, resource_report
from blastradius.setup.runtime import (
    HandshakeResult,
    expected_tools_for_profile,
    launcher_command,
    read_runtime,
    run_stdio_handshake,
)


def _dependency_report() -> dict[str, bool]:
    report: dict[str, bool] = {}
    for module in ("mcp", "networkx", "tree_sitter", "tree_sitter_typescript"):
        try:
            importlib.import_module(module)
            report[module] = True
        except (ImportError, OSError):
            report[module] = False
    return report


def _cache_report(repo_root: Path) -> dict[str, Any]:
    cache_dir = repo_root / _CACHE_DIR_NAME
    sessions_dir = cache_dir / "sessions"
    return {
        "active_session_exists": (cache_dir / "active_session.json").is_file(),
        "cache_bin_exists": (cache_dir / "cache.bin").is_file(),
        "cache_dir_exists": cache_dir.is_dir(),
        "cache_json_exists": (cache_dir / "cache.json").is_file(),
        "cache_sqlite_exists": (cache_dir / "cache.sqlite").is_file(),
        "resolved_bin_exists": (cache_dir / "resolved.bin").is_file(),
        "cochange_json_exists": (cache_dir / "git_cochange.json").is_file(),
        "coverage_map_exists": (cache_dir / "coverage_map.json").is_file(),
        "session_file_count": len(list(sessions_dir.glob("session_*.json")))
        if sessions_dir.is_dir()
        else 0,
    }


def _launcher_report(repo_root: Path, launcher: str) -> dict[str, Any]:
    runtime = read_runtime(repo_root)
    executable = Path(launcher) if launcher else None
    exists = bool(executable and executable.is_file())
    executable_ok = bool(
        exists
        and executable is not None
        and (os.name == "nt" or os.access(executable, os.X_OK))
    )
    handshake = HandshakeResult(ok=False, error="launcher is not installed")
    if executable_ok and executable is not None:
        expected = expected_tools_for_profile(str((runtime or {}).get("profile", "full")))
        handshake = run_stdio_handshake(
            (str(executable),), repo_root, timeout=10.0, expected_tools=expected
        )
    elif exists:
        handshake = HandshakeResult(ok=False, error="launcher is not executable")
    return {
        "command": f"{launcher} serve" if launcher else "",
        "executable": executable_ok,
        "exists": exists,
        "handshake": {
            "error": handshake.error,
            "ok": handshake.ok,
            "tools": list(handshake.tools),
        },
        "runtime": runtime or {},
    }


def _manifest_report(repo_root: Path) -> dict[str, Any]:
    manifest, error = manifest_status(repo_root)
    intact, reason = manifest_is_intact(repo_root)
    entries: list[dict[str, Any]] = []
    if manifest is not None:
        for entry in manifest.entries:
            entries.append(
                {
                    "owner": entry.owner,
                    "path": entry.path,
                    "present": owned_fragment_present(repo_root, entry),
                    "status": "owned" if entry.kind == "created" else "updated",
                }
            )
    return {
        "entries": entries,
        "error": error,
        "exists": manifest is not None,
        "intact": intact,
        "path": MANIFEST_REL,
        "reason": reason,
    }


def run_doctor(repo_root: Path) -> dict[str, Any]:
    """Run deterministic local checks without network access."""
    dependencies = _dependency_report()
    tools = {
        name: shutil.which(name) is not None
        for name in ("git", "basedpyright", "pyright", "tsc", "uvx")
    }
    manifest_report = _manifest_report(repo_root)
    manifest, _error = manifest_status(repo_root)
    installed = manifest is not None
    launcher = launcher_command(repo_root)[0] if installed else ""
    config_checks = {
        adapter.name: config_state(repo_root, adapter, launcher=launcher)
        for adapter in ADAPTERS
    }
    client_configs = {
        name: bool(check.get("configured") and check.get("valid"))
        for name, check in config_checks.items()
    }
    recorded_launcher = manifest.launcher if manifest is not None else ""
    launcher_matches = not installed or recorded_launcher == launcher
    launcher_report = _launcher_report(repo_root, launcher)
    launcher_report["matches_manifest"] = launcher_matches
    launcher_report["recorded"] = recorded_launcher
    resources = resource_report()
    missing = missing_resources()

    configured_clients = sorted(name for name, ok in client_configs.items() if ok)
    healthy = (
        installed
        and all(dependencies.values())
        and sys.version_info >= (3, 10)
        and not missing
    )
    if installed and manifest is not None:
        healthy = bool(
            healthy
            and launcher_matches
            and launcher_report["executable"]
            and launcher_report["handshake"]["ok"]
            and manifest_report["intact"]
            and set(manifest.clients).issubset(set(configured_clients))
        )
    manifest_clients = manifest.clients if manifest is not None else ()
    checks = {
        "configs": all(client_configs.get(name, False) for name in manifest_clients),
        "installed": installed,
        "launcher": bool(launcher_report["executable"]),
        "launcher_recorded": launcher_matches,
        "mcp_handshake": bool(launcher_report["handshake"]["ok"]),
        "manifest": bool(manifest_report["intact"]),
        "resources": not missing,
    }
    return {
        "cache": _cache_report(repo_root),
        "checks": checks,
        "client_configs": client_configs,
        "config_entries": config_checks,
        "configured_clients": configured_clients,
        "dependencies": dependencies,
        "external_tools": tools,
        "healthy": healthy,
        "installed": installed,
        "launcher": launcher_report,
        "manifest": manifest_report,
        "python_version": sys.version.split()[0],
        "repo_root": str(repo_root),
        "resources": resources,
        "version": __version__,
    }


def doctor_json(repo_root: Path) -> str:
    """Format a doctor report as deterministic JSON."""
    return json.dumps(run_doctor(repo_root), indent=2, sort_keys=True)
