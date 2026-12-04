"""BlastRadius CLI entry point: ``serve``, ``init``, and ``doctor``."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from blastradius import __version__
from blastradius.cache import _CACHE_DIR_NAME, _atomic_write_text, _ensure_cache_dir
from blastradius.hooks import claude_pre_edit

_MARKER_START = "<!-- BLASTRADIUS:START -->"
_MARKER_END = "<!-- BLASTRADIUS:END -->"
_HOOK_SCRIPT_REL = ".blastradius/hooks/pre_edit_guard.py"
_HOOK_CMD = f"python {_HOOK_SCRIPT_REL}"

_CLAUDE_SECTION = f"""{_MARKER_START}
## BlastRadius Dependency Safety

Before editing shared Python or TypeScript/TSX functions, classes, Pydantic models, FastAPI
dependencies/routes, or React component props, consult BlastRadius first:
1. Run `get_blast_radius` on target files/lines to inspect callers, contracts, and tests.
2. Run `get_symbol_context` for signatures, schema/JSX props, or callers concisely.
3. Run `verify_edit_impact` after edits with a diff and test outcomes to verify safety.
{_MARKER_END}
"""

_CURSOR_RULE = """---
description: BlastRadius impact analysis before shared edits and post-edit verification
globs: ["**/*.py", "**/*.ts", "**/*.tsx", "**/*.js", "**/*.jsx"]
alwaysApply: false
---

When modifying shared functions, classes, Pydantic models, FastAPI routes, or React UI:
1. Call `get_blast_radius` before changing signatures, return shapes, props, or API routes.
2. Inspect `blind_spots`, `boundary_violations`, `contracts`, and `co_change_files`.
3. Run `verify_edit_impact` after edits with `diff_text` and test results to verify safety.
"""


def _read_json_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return raw


def _resolve_mcp_command(*, absolute_path: bool) -> tuple[str, list[str]]:
    """Return (command, stderr_warnings) for .mcp.json and .cursor/mcp.json entries."""
    warnings: list[str] = []
    which_hit = shutil.which("blastradius")
    if not absolute_path:
        if which_hit is None:
            warnings.append(
                "[blastradius] warning: 'blastradius' is not on PATH; run "
                "'pipx ensurepath' and restart your shell (or use --absolute-path)."
            )
        return "blastradius", warnings

    resolved = which_hit
    if resolved is None:
        exe_dir = Path(sys.executable).resolve().parent
        for cand_name in ("blastradius.exe", "blastradius"):
            cand_path = exe_dir / cand_name
            if cand_path.is_file():
                resolved = str(cand_path)
                break
    if resolved is not None:
        warnings.append(
            "[blastradius] note: wrote machine-specific absolute path to MCP config; "
            "do not commit generated .mcp.json or .cursor/mcp.json."
        )
        return resolved, warnings

    warnings.append(
        "[blastradius] warning: could not locate 'blastradius' executable for "
        "--absolute-path; wrote portable 'blastradius'."
    )
    return "blastradius", warnings


def _upsert_mcp_config(config_path: Path, *, command: str = "blastradius") -> bool:
    """Idempotently add or update the ``blastradius`` entry in an MCP JSON config."""
    data = _read_json_object(config_path)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"Invalid mcpServers object in {config_path}")
    desired = {"args": ["serve"], "command": command}
    changed = servers.get("blastradius") != desired
    servers["blastradius"] = desired
    formatted = json.dumps(data, indent=2, sort_keys=True) + "\n"
    if (
        changed
        or not config_path.is_file()
        or config_path.read_text(encoding="utf-8") != formatted
    ):
        config_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(config_path, formatted)
        return True
    return False


def _resolve_hook_command(*, absolute_path: bool) -> tuple[str, list[str]]:
    """Return (command, stderr_warnings) for ``.claude/settings.json`` PreToolUse hook."""
    warnings: list[str] = []
    is_windows = sys.platform.startswith("win")
    candidates = ("python", "py") if is_windows else ("python3", "python")
    default_interp = "python" if is_windows else "python3"

    matched_name: str | None = None
    matched_path: str | None = None
    for cand in candidates:
        hit = shutil.which(cand)
        if hit is not None:
            matched_name = cand
            matched_path = hit
            break

    if not absolute_path:
        if matched_name is not None:
            return f"{matched_name} {_HOOK_SCRIPT_REL}", warnings
        warnings.append(
            f"[blastradius] warning: no Python interpreter ({'/'.join(candidates)}) "
            f"found on PATH; wrote portable '{default_interp}' for PreToolUse hook."
        )
        return f"{default_interp} {_HOOK_SCRIPT_REL}", warnings

    resolved_interp = matched_path or sys.executable
    if resolved_interp:
        interp_token = f'"{resolved_interp}"' if " " in resolved_interp else resolved_interp
        warnings.append(
            "[blastradius] note: wrote machine-specific absolute interpreter path to "
            ".claude/settings.json; do not commit generated .claude/settings.json."
        )
        return f"{interp_token} {_HOOK_SCRIPT_REL}", warnings

    warnings.append(
        "[blastradius] warning: could not locate Python interpreter for "
        f"--absolute-path; wrote portable '{default_interp}' for PreToolUse hook."
    )
    return f"{default_interp} {_HOOK_SCRIPT_REL}", warnings


def _upsert_claude_settings(
    settings_path: Path, *, hook_command: str = _HOOK_CMD
) -> bool:
    """Idempotently register the BlastRadius PreToolUse hook in ``.claude/settings.json``."""
    data = _read_json_object(settings_path)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"Invalid hooks object in {settings_path}")
    pre_tool = hooks.setdefault("PreToolUse", [])
    if not isinstance(pre_tool, list):
        raise ValueError(f"Invalid hooks.PreToolUse list in {settings_path}")

    desired_entry = {
        "hooks": [{"command": hook_command, "type": "command"}],
        "matcher": "Edit|Write|MultiEdit|Bash",
    }
    filtered = [
        item
        for item in pre_tool
        if not (
            isinstance(item, dict)
            and any(
                isinstance(h, dict) and "pre_edit_guard.py" in str(h.get("command", ""))
                for h in item.get("hooks", [])
                if isinstance(item.get("hooks"), list)
            )
        )
    ]
    filtered.append(desired_entry)
    hooks["PreToolUse"] = filtered
    formatted = json.dumps(data, indent=2, sort_keys=True) + "\n"
    if not settings_path.is_file() or settings_path.read_text(encoding="utf-8") != formatted:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(settings_path, formatted)
        return True
    return False


def _upsert_claude_md(claude_md_path: Path) -> bool:
    """Idempotently write or update the BlastRadius section inside ``CLAUDE.md``."""
    if claude_md_path.is_file():
        existing = claude_md_path.read_text(encoding="utf-8-sig")
    else:
        existing = ""

    if _MARKER_START in existing and _MARKER_END in existing:
        start_idx = existing.index(_MARKER_START)
        end_idx = existing.index(_MARKER_END) + len(_MARKER_END)
        if end_idx < len(existing) and existing[end_idx] == "\n":
            end_idx += 1
        updated = existing[:start_idx] + _CLAUDE_SECTION + existing[end_idx:]
    elif existing.strip():
        sep = "\n\n" if not existing.endswith("\n\n") else ""
        updated = existing.rstrip() + sep + _CLAUDE_SECTION
    else:
        updated = _CLAUDE_SECTION

    if claude_md_path.is_file() and existing == updated:
        return False
    _atomic_write_text(claude_md_path, updated)
    return True


def _install_hook_script(repo_root: Path) -> bool:
    """Install standalone stdlib-only hook script under ``.blastradius/hooks/``."""
    cache_dir = _ensure_cache_dir(repo_root)
    hooks_dir = cache_dir / "hooks"
    hooks_dir.mkdir(exist_ok=True)
    target = hooks_dir / "pre_edit_guard.py"
    source_text = Path(claude_pre_edit.__file__).read_text(encoding="utf-8")
    if target.is_file() and target.read_text(encoding="utf-8") == source_text:
        return False
    _atomic_write_text(target, source_text)
    return True


def run_init(
    repo_root: Path,
    *,
    client: str = "all",
    absolute_path: bool = False,
) -> dict[str, Any]:
    """Configure Claude Code and/or Cursor integration idempotently inside ``repo_root``."""
    if not repo_root.is_dir():
        raise ValueError(f"repo_path is not a directory: {repo_root}")
    clients = ["claude", "cursor"] if client == "all" else [client]
    updated_files: list[str] = []
    mcp_cmd, stderr_notes = _resolve_mcp_command(absolute_path=absolute_path)

    _ensure_cache_dir(repo_root)
    if "claude" in clients:
        hook_cmd, hook_notes = _resolve_hook_command(absolute_path=absolute_path)
        stderr_notes.extend(hook_notes)
        if _install_hook_script(repo_root):
            updated_files.append(".blastradius/hooks/pre_edit_guard.py")
        if _upsert_mcp_config(repo_root / ".mcp.json", command=mcp_cmd):
            updated_files.append(".mcp.json")
        if _upsert_claude_settings(
            repo_root / ".claude" / "settings.json", hook_command=hook_cmd
        ):
            updated_files.append(".claude/settings.json")
        if _upsert_claude_md(repo_root / "CLAUDE.md"):
            updated_files.append("CLAUDE.md")

    if "cursor" in clients:
        if _upsert_mcp_config(repo_root / ".cursor" / "mcp.json", command=mcp_cmd):
            updated_files.append(".cursor/mcp.json")
        rule_path = repo_root / ".cursor" / "rules" / "blastradius.mdc"
        if not rule_path.is_file() or rule_path.read_text(encoding="utf-8") != _CURSOR_RULE:
            rule_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(rule_path, _CURSOR_RULE)
            updated_files.append(".cursor/rules/blastradius.mdc")

    for note in stderr_notes:
        print(note, file=sys.stderr)

    return {
        "client": client,
        "repo_root": str(repo_root),
        "status": "ok",
        "updated_files": sorted(updated_files),
    }


def run_doctor(repo_root: Path) -> dict[str, Any]:
    """Run local environment, config, and cache health checks without external network."""
    deps: dict[str, bool] = {}
    for mod_name in ("mcp", "networkx", "tree_sitter", "tree_sitter_typescript"):
        try:
            importlib.import_module(mod_name)
            deps[mod_name] = True
        except ImportError:
            deps[mod_name] = False

    tools = {
        name: shutil.which(name) is not None
        for name in ("git", "basedpyright", "pyright", "tsc", "uvx")
    }
    cache_dir = repo_root / _CACHE_DIR_NAME
    sessions_dir = cache_dir / "sessions"
    cache_info = {
        "cache_dir_exists": cache_dir.is_dir(),
        "cache_json_exists": (cache_dir / "cache.json").is_file(),
        "cochange_json_exists": (cache_dir / "git_cochange.json").is_file(),
        "coverage_map_exists": (cache_dir / "coverage_map.json").is_file(),
        "active_session_exists": (cache_dir / "active_session.json").is_file(),
        "session_file_count": len(list(sessions_dir.glob("session_*.json")))
        if sessions_dir.is_dir()
        else 0,
    }
    client_configs = {
        "claude_mcp": (repo_root / ".mcp.json").is_file(),
        "claude_settings": (repo_root / ".claude" / "settings.json").is_file(),
        "claude_hook": (cache_dir / "hooks" / "pre_edit_guard.py").is_file(),
        "claude_md": (repo_root / "CLAUDE.md").is_file(),
        "cursor_mcp": (repo_root / ".cursor" / "mcp.json").is_file(),
        "cursor_rule": (repo_root / ".cursor" / "rules" / "blastradius.mdc").is_file(),
    }
    healthy = all(deps.values()) and sys.version_info >= (3, 10)
    return {
        "cache": cache_info,
        "client_configs": client_configs,
        "dependencies": deps,
        "external_tools": tools,
        "healthy": healthy,
        "python_version": sys.version.split()[0],
        "repo_root": str(repo_root),
        "version": __version__,
    }


def _resolve_cli_repo(raw_repo: str | None) -> Path:
    return Path(raw_repo).expanduser().resolve() if raw_repo else Path.cwd().resolve()


def main(argv: list[str] | None = None) -> int:
    """Dispatch CLI subcommands; default/``serve`` stays silent on stdout for MCP."""
    parser = argparse.ArgumentParser(
        prog="blastradius",
        description="BlastRadius AST/call-graph MCP server and onboarding CLI.",
    )
    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser("serve", help="Run the BlastRadius MCP server over stdio.")

    p_init = subparsers.add_parser("init", help="Configure MCP and agent rules for a repo.")
    p_init.add_argument(
        "--client",
        choices=("claude", "cursor", "all"),
        default="all",
        help="Target agent client config to generate.",
    )
    p_init.add_argument("--repo", default=None, help="Repository root path (default: cwd).")
    p_init.add_argument(
        "--absolute-path",
        action="store_true",
        help="Write resolved executable path into MCP config instead of portable 'blastradius'.",
    )
    p_init.add_argument("--json", action="store_true", help="Emit JSON summary.")

    p_doc = subparsers.add_parser("doctor", help="Check runtime dependencies, tools, and cache.")
    p_doc.add_argument("--repo", default=None, help="Repository root path (default: cwd).")
    p_doc.add_argument("--json", action="store_true", help="Emit JSON report.")

    args = parser.parse_args(argv)
    if args.command in (None, "serve"):
        from blastradius.server import main as server_main

        server_main()
        return 0

    repo_root = _resolve_cli_repo(getattr(args, "repo", None))
    if args.command == "init":
        try:
            res = run_init(
                repo_root, client=args.client, absolute_path=bool(args.absolute_path)
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(res, indent=2, sort_keys=True))
        else:
            changed = ", ".join(res["updated_files"]) or "no changes (already up to date)"
            print(f"BlastRadius init ({res['client']}) in {res['repo_root']}: {changed}")
        return 0

    if args.command == "doctor":
        report = run_doctor(repo_root)
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            status = "OK" if report["healthy"] else "UNHEALTHY"
            ver = report["version"]
            pyv = report["python_version"]
            print(f"BlastRadius {ver} doctor [{status}] python={pyv}")
            print(f"  deps:  {report['dependencies']}")
            print(f"  tools: {report['external_tools']}")
            print(f"  cache: {report['cache']}")
        return 0 if report["healthy"] else 1

    return os.EX_OK if hasattr(os, "EX_OK") else 0


if __name__ == "__main__":
    raise SystemExit(main())
