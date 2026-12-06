"""Surgical text edits for client config, instruction, and hook files."""

from __future__ import annotations

import json
import re
import shutil
import sys
from typing import Any

from blastradius.setup import resources

_MARKER_RE = re.compile(
    r"<!--\s*(?i:blastradius):(?i:start)\s*-->.*?"
    r"<!--\s*(?i:blastradius):(?i:end)\s*-->",
    re.DOTALL,
)
TOML_TABLE = "[mcp_servers.blastradius]"
_CURSOR_FRONTMATTER = (
    "---\n"
    "description: BlastRadius impact analysis before shared edits\n"
    'globs: ["**/*.py", "**/*.ts", "**/*.tsx", "**/*.js", "**/*.jsx"]\n'
    "alwaysApply: false\n"
    "---\n\n"
)


def upsert_marker(text: str) -> str:
    """Insert or replace the exact one-line BlastRadius routing rule."""
    if not text.strip():
        return resources.ROUTING_RULE + "\n"
    if _MARKER_RE.search(text):
        updated = _MARKER_RE.sub(resources.ROUTING_RULE, text)
    else:
        updated = text.rstrip("\n") + "\n\n" + resources.ROUTING_RULE
    return updated.rstrip("\n") + "\n"


def remove_marker(text: str) -> str:
    """Remove the owned routing rule while preserving the rest of a user file."""
    match = _MARKER_RE.search(text)
    if match is None:
        return text
    updated = text[: match.start()] + text[match.end() :]
    updated = re.sub(r"\n{3,}", "\n\n", updated)
    if match.start() == 0:
        updated = updated.lstrip("\n")
    if not updated.strip():
        return ""
    return updated.rstrip("\n") + "\n"


def upsert_cursor_rule(text: str) -> str:
    """Seed Cursor rule frontmatter once, then maintain only the marker block."""
    if not text.strip():
        return upsert_marker(_CURSOR_FRONTMATTER)
    return upsert_marker(text)


def json_text(raw: str | None, path: str) -> dict[str, Any]:
    """Parse a JSON object, treating an absent/empty file as an empty object."""
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"expected a JSON object in {path}")
    return data


def set_json_key(raw: str | None, path: str, key: str, value: Any) -> str:
    """Set a dotted JSON key while preserving every unrelated setting."""
    data = json_text(raw, path)
    node: dict[str, Any] = data
    for part in key.split(".")[:-1]:
        child = node.setdefault(part, {})
        if not isinstance(child, dict):
            raise ValueError(f"{path}: {part} must be an object")
        node = child
    node[key.split(".")[-1]] = value
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def json_entry(launcher: tuple[str, ...]) -> dict[str, Any]:
    """Return the canonical MCP server entry; every client launches ``serve``."""
    return {"args": ["serve"], "command": launcher[0]}


def _toml_quote(value: str) -> str:
    return json.dumps(value)


def _section_bounds(lines: list[str], header: str) -> tuple[int, int] | None:
    start = next((i for i, line in enumerate(lines) if line.strip() == header), None)
    if start is None:
        return None
    for i in range(start + 1, len(lines)):
        if lines[i].lstrip().startswith("["):
            return start, i
    return start, len(lines)


def toml_table(raw: str | None, launcher: tuple[str, ...]) -> str:
    """Insert or replace only the ``[mcp_servers.blastradius]`` TOML table."""
    block = "\n".join(
        (
            TOML_TABLE,
            f"command = {_toml_quote(launcher[0])}",
            'args = ["serve"]',
            "startup_timeout_sec = 30",
        )
    )
    existing = raw or ""
    lines = existing.splitlines()
    bounds = _section_bounds(lines, TOML_TABLE)
    if bounds is None:
        prefix = existing.rstrip()
        separator = "\n\n" if prefix else ""
        return f"{prefix}{separator}{block}\n"
    start, end = bounds
    updated = lines[:start] + block.splitlines() + lines[end:]
    return "\n".join(updated).rstrip() + "\n"


def toml_remove_table(text: str) -> str:
    """Remove only the owned ``[mcp_servers.blastradius]`` table."""
    lines = text.splitlines()
    bounds = _section_bounds(lines, TOML_TABLE)
    if bounds is None:
        return text
    start, end = bounds
    updated = lines[:start] + lines[end:]
    return "\n".join(updated).rstrip() + "\n" if updated else ""


def hook_command(*, absolute_path: bool) -> tuple[str, tuple[str, ...]]:
    """Return the Claude PreToolUse command and any portability warning."""
    script = ".blastradius/hooks/pre_edit_guard.py"
    if absolute_path:
        return (
            f'"{sys.executable}" {script}',
            (
                "[blastradius] note: wrote a machine-specific absolute interpreter path "
                "to .claude/settings.json; do not commit it.",
            ),
        )
    is_windows = sys.platform.startswith("win")
    names = ("python", "py") if is_windows else ("python3", "python")
    fallback = "python" if is_windows else "python3"
    found = next((name for name in names if shutil.which(name) is not None), None)
    if found is None:
        return (
            f"{fallback} {script}",
            (
                f"[blastradius] warning: no Python interpreter ({'/'.join(names)}) "
                f"found on PATH; using portable fallback {fallback!r}.",
            ),
        )
    return f"{found} {script}", ()


def claude_settings(raw: str | None, command: str) -> str:
    """Register only the BlastRadius PreToolUse hook, preserving user hooks."""
    data = json_text(raw, ".claude/settings.json")
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(".claude/settings.json: hooks must be an object")
    pre_tool = hooks.setdefault("PreToolUse", [])
    if not isinstance(pre_tool, list):
        raise ValueError(".claude/settings.json: hooks.PreToolUse must be a list")
    filtered = [
        item
        for item in pre_tool
        if not (
            isinstance(item, dict)
            and any(
                isinstance(hook, dict) and "pre_edit_guard.py" in str(hook.get("command", ""))
                for hook in item.get("hooks", [])
                if isinstance(item.get("hooks"), list)
            )
        )
    ]
    filtered.append(
        {
            "hooks": [{"command": command, "type": "command"}],
            "matcher": "Edit|Write|MultiEdit|Bash",
        }
    )
    hooks["PreToolUse"] = filtered
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def _toml_basic_string(value: str) -> str:
    """Decode a TOML basic string; BlastRadius writes generated values with JSON quoting."""
    try:
        decoded = json.loads(f'"{value}"')
    except json.JSONDecodeError:
        return value
    return decoded if isinstance(decoded, str) else value


def _toml_entry_fallback(raw: str) -> dict[str, Any] | None:
    lines = raw.splitlines()
    bounds = _section_bounds(lines, TOML_TABLE)
    if bounds is None:
        return None
    start, end = bounds
    body = "\n".join(lines[start + 1 : end])
    command_match = re.search(r'^\s*command\s*=\s*"((?:[^"\\]|\\.)*)"', body, re.MULTILINE)
    args_match = re.search(r"^\s*args\s*=\s*(\[[^\]]*\])", body, re.MULTILINE)
    try:
        args = json.loads(args_match.group(1)) if args_match else []
    except json.JSONDecodeError:
        args = []
    command = _toml_basic_string(command_match.group(1)) if command_match else ""
    return {
        "args": args if isinstance(args, list) else [],
        "command": command,
    }


def read_mcp_entry(raw: str, *, is_toml: bool) -> dict[str, Any] | None:
    """Return the effective ``blastradius`` MCP entry from JSON or TOML config text."""
    if is_toml:
        try:
            import tomllib  # type: ignore[import-not-found]
        except ImportError:
            return _toml_entry_fallback(raw)
        try:
            data = tomllib.loads(raw)
        except ValueError:
            return None
        entry = data.get("mcp_servers", {}).get("blastradius")
        return entry if isinstance(entry, dict) else None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    entry = data.get("mcpServers", {}).get("blastradius") if isinstance(data, dict) else None
    return entry if isinstance(entry, dict) else None
