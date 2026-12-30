"""Surgical text edits for client config, instruction, and hook files."""

from __future__ import annotations

import json
import re
import shutil
import sys
from typing import Any

from blastradius.setup import resources
from blastradius.setup.jsonc import (
    JsoncEditError,
    has_jsonc_syntax,
    parse_jsonc,
    surgical_remove_jsonc_key,
    surgical_set_jsonc_key,
)

_MARKER_RE = re.compile(
    r"<!--\s*(?i:blastradius):(?i:start)\s*-->.*?"
    r"<!--\s*(?i:blastradius):(?i:end)\s*-->",
    re.DOTALL,
)
TOML_TABLE = "[mcp_servers.blastradius]"
_OWNED_HOOK_REL = ".blastradius/hooks/pre_edit_guard.py"
_OWNED_HOOK_CMD_RE = re.compile(
    r'(?:^|[\s"\'])\.blastradius/hooks/pre_edit_guard\.py(?:$|[\s"\'])'
)
_TOML_HEADER_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
_CURSOR_FRONTMATTER = (
    "---\n"
    "description: BlastRadius impact analysis before shared edits\n"
    'globs: ["**/*.py", "**/*.ts", "**/*.tsx", "**/*.js", "**/*.jsx"]\n'
    "alwaysApply: false\n"
    "---\n\n"
)


def is_owned_claude_hook(hook: Any) -> bool:
    """Return True only when a Claude hook entry runs BlastRadius's exact guard script."""
    if not isinstance(hook, dict):
        return False
    cmd = str(hook.get("command", "")).replace("\\", "/").strip()
    return _OWNED_HOOK_CMD_RE.search(cmd) is not None


def _strip_owned_claude_hooks(hook_entries: list[Any]) -> tuple[list[Any], bool]:
    """Remove only BlastRadius-owned hooks from hook event entries."""
    kept: list[Any] = []
    changed = False
    for item in hook_entries:
        if not isinstance(item, dict) or not isinstance(item.get("hooks"), list):
            kept.append(item)
            continue
        hooks_list = item["hooks"]
        remaining = [hook for hook in hooks_list if not is_owned_claude_hook(hook)]
        if len(remaining) == len(hooks_list):
            kept.append(item)
            continue
        changed = True
        if remaining:
            updated_item = dict(item)
            updated_item["hooks"] = remaining
            kept.append(updated_item)
    return kept, changed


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
    """Parse a JSON/JSONC object, treating an absent/empty file as an empty object."""
    return parse_jsonc(raw, path)


def _format_snippet_error(path: str, snippet_obj: dict[str, Any], detail: str) -> ValueError:
    snippet = json.dumps(snippet_obj, indent=2, sort_keys=True)
    return ValueError(
        f"cannot surgically edit JSONC in {path} ({detail}); add this snippet manually:\n{snippet}"
    )


def set_json_key(raw: str | None, path: str, key: str, value: Any) -> str:
    """Set a dotted JSON/JSONC key while preserving comments and unrelated settings."""
    if raw and has_jsonc_syntax(raw):
        try:
            return surgical_set_jsonc_key(raw, path, key, value)
        except JsoncEditError as exc:
            parts = key.split(".")
            snippet: dict[str, Any] = value
            for part in reversed(parts):
                snippet = {part: snippet}
            raise _format_snippet_error(path, snippet, str(exc)) from exc
    data = json_text(raw, path)
    node: dict[str, Any] = data
    for part in key.split(".")[:-1]:
        child = node.setdefault(part, {})
        if not isinstance(child, dict):
            raise ValueError(f"{path}: {part} must be an object")
        node = child
    node[key.split(".")[-1]] = value
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def remove_json_key(raw: str, path: str, key: str) -> str:
    """Remove a dotted key from JSON or JSONC while preserving comments."""
    if has_jsonc_syntax(raw):
        try:
            return surgical_remove_jsonc_key(raw, path, key)
        except JsoncEditError as exc:
            raise ValueError(
                f"cannot surgically remove {key} from JSONC in {path}: {exc}"
            ) from exc
    data = json_text(raw, path)
    node: Any = data
    parts = key.split(".")
    for part in parts[:-1]:
        if not isinstance(node, dict) or part not in node:
            return raw
        node = node[part]
    if not isinstance(node, dict) or parts[-1] not in node:
        return raw
    del node[parts[-1]]
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def json_entry(launcher: tuple[str, ...]) -> dict[str, Any]:
    """Return the canonical MCP server entry; every client launches ``serve``."""
    return {"args": ["serve"], "command": launcher[0]}


def _toml_quote(value: str) -> str:
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise ValueError("TOML string contains invalid UTF-16 surrogate code point")
    return json.dumps(value, ensure_ascii=False)


def _toml_table_name(line: str) -> str | None:
    match = _TOML_HEADER_RE.match(line)
    if not match:
        return None
    inner = ".".join(part.strip() for part in match.group(1).split("."))
    return f"[{inner}]"


def _section_bounds(lines: list[str], header: str) -> tuple[int, int] | None:
    start: int | None = None
    in_array_depth = 0
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if in_array_depth == 0:
            tname = _toml_table_name(line)
            if tname is not None:
                if start is None and tname == header:
                    start = idx
                    continue
                if start is not None:
                    return start, idx
        if not stripped.startswith("#"):
            in_str = False
            escape = False
            for ch in line:
                if in_str:
                    if escape:
                        escape = False
                    elif ch == "\\":
                        escape = True
                    elif ch == '"':
                        in_str = False
                    continue
                if ch == '"':
                    in_str = True
                elif ch == "#":
                    break
                elif ch == "[":
                    in_array_depth += 1
                elif ch == "]" and in_array_depth > 0:
                    in_array_depth -= 1
    return (start, len(lines)) if start is not None else None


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
    """Return the Claude Stop command and any portability warning."""
    script = _OWNED_HOOK_REL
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
    """Register BlastRadius PreToolUse and Stop hooks, preserving user hooks."""
    data = json_text(raw, ".claude/settings.json")
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(".claude/settings.json: hooks must be an object")

    pre_entries = hooks.setdefault("PreToolUse", [])
    if not isinstance(pre_entries, list):
        raise ValueError(".claude/settings.json: hooks.PreToolUse must be a list")
    filtered_pre, _ = _strip_owned_claude_hooks(pre_entries)
    new_pre_entry = {
        "hooks": [{"command": command, "type": "command"}],
        "matcher": "Edit|Write|MultiEdit",
    }
    filtered_pre.append(new_pre_entry)

    stop_entries = hooks.setdefault("Stop", [])
    if not isinstance(stop_entries, list):
        raise ValueError(".claude/settings.json: hooks.Stop must be a list")
    filtered_stop, _ = _strip_owned_claude_hooks(stop_entries)
    new_stop_entry = {
        "hooks": [{"command": command, "type": "command"}],
    }
    filtered_stop.append(new_stop_entry)

    if raw and has_jsonc_syntax(raw):
        try:
            updated = surgical_set_jsonc_key(
                raw, ".claude/settings.json", "hooks.PreToolUse", filtered_pre
            )
            return surgical_set_jsonc_key(
                updated, ".claude/settings.json", "hooks.Stop", filtered_stop
            )
        except JsoncEditError as exc:
            raise _format_snippet_error(
                ".claude/settings.json",
                {"hooks": {"PreToolUse": [new_pre_entry], "Stop": [new_stop_entry]}},
                str(exc),
            ) from exc
    hooks["PreToolUse"] = filtered_pre
    hooks["Stop"] = filtered_stop
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def remove_claude_hook(raw: str) -> str:
    """Remove current and legacy registrations owned by this package."""
    return _remove_hook_event(_remove_hook_event(raw, "PreToolUse"), "Stop")


def _remove_hook_event(raw: str, event: str) -> str:
    data = json_text(raw, ".claude/settings.json")
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return raw
    hook_entries = hooks.get(event)
    if not isinstance(hook_entries, list):
        return raw
    kept, changed = _strip_owned_claude_hooks(hook_entries)
    if not changed:
        return raw
    if has_jsonc_syntax(raw):
        try:
            return surgical_set_jsonc_key(
                raw, ".claude/settings.json", f"hooks.{event}", kept
            )
        except JsoncEditError as exc:
            raise ValueError(
                f"cannot surgically update JSONC in .claude/settings.json: {exc}"
            ) from exc
    hooks[event] = kept
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def _toml_basic_string(value: str) -> str:
    """Decode a TOML basic string, supporting both \\uXXXX and \\UXXXXXXXX escapes."""
    def _replace_unicode(match: re.Match[str]) -> str:
        code = int(match.group(1), 16)
        if 0xD800 <= code <= 0xDFFF or code > 0x10FFFF:
            return match.group(0)
        return chr(code)

    pre = re.sub(r"\\U([0-9a-fA-F]{8})", _replace_unicode, value)
    try:
        decoded = json.loads(f'"{pre}"')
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
    args_match = re.search(r"^\s*args\s*=\s*(\[[^\]]*\])", body, re.MULTILINE | re.DOTALL)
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
    """Return the effective ``blastradius`` MCP entry from JSON/JSONC or TOML config text."""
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
        data = parse_jsonc(raw, "mcp_config")
    except ValueError:
        return None
    entry = data.get("mcpServers", {}).get("blastradius") if isinstance(data, dict) else None
    return entry if isinstance(entry, dict) else None
