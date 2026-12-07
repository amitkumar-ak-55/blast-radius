"""Repo-local adapters for Claude Code, Cursor, Codex, and Gemini CLI."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from blastradius.hooks import claude_pre_edit
from blastradius.setup import resources
from blastradius.setup.config_files import (
    claude_settings,
    hook_command,
    json_entry,
    read_mcp_entry,
    set_json_key,
    toml_table,
    upsert_cursor_rule,
    upsert_marker,
)
from blastradius.setup.plan import FileChange, InstallPlan, make_change
from blastradius.setup.runtime import launcher_command, runtime_changes

ADAPTER_NAMES: tuple[str, ...] = ("claude", "cursor", "codex", "gemini")
_HOOK_SCRIPT = ".blastradius/hooks/pre_edit_guard.py"


@dataclass(frozen=True)
class Adapter:
    """One client's repo-local config, instruction, and skill locations."""

    name: str
    label: str
    mcp_path: str
    instruction_path: str
    skill_dir: str
    detect_paths: tuple[str, ...]
    executables: tuple[str, ...]


ADAPTERS: tuple[Adapter, ...] = (
    Adapter(
        "claude",
        "Claude Code",
        ".mcp.json",
        "CLAUDE.md",
        ".claude/skills/blastradius",
        (".claude", "CLAUDE.md", ".mcp.json"),
        ("claude",),
    ),
    Adapter(
        "cursor",
        "Cursor",
        ".cursor/mcp.json",
        ".cursor/rules/blastradius.mdc",
        ".cursor/skills/blastradius",
        (".cursor", ".cursor/mcp.json"),
        ("cursor",),
    ),
    Adapter(
        "codex",
        "Codex CLI",
        ".codex/config.toml",
        "AGENTS.md",
        ".agents/skills/blastradius",
        (".codex", "AGENTS.md"),
        ("codex",),
    ),
    Adapter(
        "gemini",
        "Gemini CLI",
        ".gemini/settings.json",
        "GEMINI.md",
        ".gemini/skills/blastradius",
        (".gemini", "GEMINI.md"),
        ("gemini",),
    ),
)


def get_adapter(name: str) -> Adapter:
    """Return an adapter by name, raising a helpful error for unknown names."""
    for adapter in ADAPTERS:
        if adapter.name == name:
            return adapter
    raise ValueError(f"unknown client {name!r}; choose from {', '.join(ADAPTER_NAMES)}")


def _flatten_clients(raw: Iterable[str] | None) -> list[str]:
    values: list[str] = []
    for item in raw or ():
        values.extend(part.strip() for part in str(item).split(",") if part.strip())
    return values


def normalize_clients(
    requested: Iterable[str] | None, detected: Iterable[str]
) -> tuple[str, ...]:
    """Resolve ``all``/comma-separated selections into a deterministic client tuple."""
    values = _flatten_clients(requested)
    if not values:
        values = list(detected) or ["claude"]
    unknown = sorted(set(values).difference((*ADAPTER_NAMES, "all")))
    if unknown:
        raise ValueError(
            f"unknown client(s) {', '.join(unknown)}; choose from "
            f"{', '.join((*ADAPTER_NAMES, 'all'))}"
        )
    if "all" in values:
        return ADAPTER_NAMES
    selected = set(values)
    return tuple(name for name in ADAPTER_NAMES if name in selected)


def detect_clients(repo_root: Path) -> list[str]:
    """Return clients with repo-local or PATH evidence, in adapter order."""
    detected: list[str] = []
    for adapter in ADAPTERS:
        has_path = any((repo_root / Path(rel)).exists() for rel in adapter.detect_paths)
        has_command = any(shutil.which(exe) is not None for exe in adapter.executables)
        if has_path or has_command:
            detected.append(adapter.name)
    return detected


def detection_evidence(repo_root: Path) -> dict[str, list[str]]:
    """Return sorted human-readable evidence for every adapter."""
    evidence: dict[str, list[str]] = {}
    for adapter in ADAPTERS:
        found = [
            f"found {rel}"
            for rel in adapter.detect_paths
            if (repo_root / Path(rel)).exists()
        ]
        found.extend(
            f"found {exe} on PATH"
            for exe in adapter.executables
            if shutil.which(exe) is not None
        )
        evidence[adapter.name] = sorted(found)
    return evidence


def _skill_changes(repo_root: Path, adapter: Adapter) -> list[FileChange]:
    return [
        make_change(
            repo_root,
            f"{adapter.skill_dir}/{name}",
            text,
            operation="whole_file",
            owner=adapter.name,
            description="packaged skill resource",
        )
        for name, text in sorted(resources.skill_files().items())
    ]


def _mcp_change(
    repo_root: Path, adapter: Adapter, launcher: tuple[str, ...]
) -> FileChange:
    mcp_path = repo_root / Path(adapter.mcp_path)
    raw = mcp_path.read_text(encoding="utf-8-sig") if mcp_path.is_file() else None
    if adapter.mcp_path.endswith(".toml"):
        after = toml_table(raw, launcher)
        return make_change(
            repo_root,
            adapter.mcp_path,
            after,
            operation="toml_table",
            owner=adapter.name,
            anchor="[mcp_servers.blastradius]",
            description="MCP server entry",
        )
    after = set_json_key(raw, adapter.mcp_path, "mcpServers.blastradius", json_entry(launcher))
    return make_change(
        repo_root,
        adapter.mcp_path,
        after,
        operation="json_key",
        owner=adapter.name,
        anchor="mcpServers.blastradius",
        description="MCP server entry",
    )


def _instruction_change(repo_root: Path, adapter: Adapter) -> FileChange:
    path = repo_root / Path(adapter.instruction_path)
    raw = path.read_text(encoding="utf-8-sig") if path.is_file() else None
    after = (
        upsert_cursor_rule(raw or "")
        if adapter.name == "cursor"
        else upsert_marker(raw or "")
    )
    return make_change(
        repo_root,
        adapter.instruction_path,
        after,
        operation="marker_block",
        owner=adapter.name,
        anchor=resources.MARKER_START,
        description="routing rule",
    )


def _claude_changes(
    repo_root: Path, *, absolute_path: bool
) -> tuple[list[FileChange], list[str]]:
    hook_text = Path(claude_pre_edit.__file__).read_text(encoding="utf-8")
    settings_path = repo_root / ".claude/settings.json"
    raw_settings = (
        settings_path.read_text(encoding="utf-8-sig") if settings_path.is_file() else None
    )
    command, warnings = hook_command(absolute_path=absolute_path)
    changes = [
        make_change(
            repo_root,
            _HOOK_SCRIPT,
            hook_text,
            operation="whole_file",
            owner="claude",
            description="pre-edit hook",
        ),
        make_change(
            repo_root,
            ".claude/settings.json",
            claude_settings(raw_settings, command),
            operation="claude_hook",
            owner="claude",
            anchor="pre_edit_guard.py",
            description="pre-edit hook registration",
        ),
    ]
    return changes, list(warnings)


def _adapter_changes(
    repo_root: Path,
    adapter: Adapter,
    launcher: tuple[str, ...],
    *,
    absolute_path: bool,
) -> tuple[list[FileChange], list[str]]:
    changes = _skill_changes(repo_root, adapter)
    changes.append(_mcp_change(repo_root, adapter, launcher))
    changes.append(_instruction_change(repo_root, adapter))
    warnings: list[str] = []
    if adapter.name == "claude":
        claude_changes, claude_warnings = _claude_changes(
            repo_root, absolute_path=absolute_path
        )
        changes.extend(claude_changes)
        warnings.extend(claude_warnings)
    return changes, warnings


def build_install_plan(
    repo_root: Path,
    clients: Iterable[str],
    *,
    package_version: str,
    absolute_path: bool = False,
    profile: str = "full",
    output_profile: str = "full",
) -> InstallPlan:
    """Build the complete onboarding transaction without writing anything."""
    unknown = sorted(set(clients).difference(ADAPTER_NAMES))
    if unknown:
        raise ValueError(
            f"unknown client(s) {', '.join(unknown)}; choose from "
            f"{', '.join(ADAPTER_NAMES)}"
        )
    selected = tuple(name for name in ADAPTER_NAMES if name in set(clients))
    if not selected:
        raise ValueError("at least one client must be selected")
    launcher = launcher_command(repo_root)
    changes: list[FileChange] = list(
        runtime_changes(
            repo_root,
            package_version,
            profile=profile,
            output_profile=output_profile,
        )
    )
    warnings: list[str] = []
    changes.append(
        make_change(
            repo_root,
            ".blastradius/.gitignore",
            "*\n",
            operation="whole_file",
            owner="cache",
            description="cache ignore file",
        )
    )
    for name in selected:
        adapter_changes, adapter_warnings = _adapter_changes(
            repo_root,
            get_adapter(name),
            launcher,
            absolute_path=absolute_path,
        )
        changes.extend(adapter_changes)
        warnings.extend(adapter_warnings)
    deduped: dict[str, FileChange] = {}
    for change in changes:
        deduped.setdefault(change.path, change)
    return InstallPlan(
        repo_root=repo_root,
        clients=selected,
        launcher_command=launcher,
        changes=tuple(sorted(deduped.values(), key=lambda item: item.path)),
        warnings=tuple(warnings),
    )


def config_state(
    repo_root: Path, adapter: Adapter, *, launcher: str = ""
) -> dict[str, Any]:
    """Return the effective MCP entry and whether it launches ``serve`` correctly."""
    path = repo_root / Path(adapter.mcp_path)
    if not path.is_file():
        return {"configured": False, "path": adapter.mcp_path, "valid": False}
    try:
        raw = path.read_text(encoding="utf-8-sig")
        entry = read_mcp_entry(raw, is_toml=adapter.mcp_path.endswith(".toml"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return {"configured": True, "path": adapter.mcp_path, "valid": False}
    if entry is None:
        return {"configured": True, "path": adapter.mcp_path, "valid": False}
    args = entry.get("args", [])
    command = str(entry.get("command", ""))
    valid = isinstance(args, list) and "serve" in args and bool(command)
    if launcher:
        valid = valid and command == launcher
    return {
        "args": args,
        "command": command,
        "configured": True,
        "path": adapter.mcp_path,
        "valid": valid,
    }
