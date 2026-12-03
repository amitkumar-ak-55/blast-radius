#!/usr/bin/env python3
"""Standalone stdlib-only Claude Code PreToolUse blast-radius guard (<15ms).

Reads hook payload JSON from stdin and checks ``.blastradius/active_session.json``
to nudge when editing source files or running shell file mutations without prior
``get_blast_radius`` consultation. Always fails open (exit 0) on missing or corrupt state.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

_CODE_SUFFIXES = frozenset({".py", ".ts", ".tsx", ".js", ".jsx"})
_FILE_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_SHELL_MUTATION_RE = re.compile(r"(?:\bsed\s+-i|\btee\b|>>?)")
_CODE_TOKEN_RE = re.compile(r"([A-Za-z0-9_./\\-]+\.(?:py|tsx|ts|jsx|js))\b")


def _find_repo_root(start: Path) -> Path | None:
    """Walk upward from start looking for .blastradius/active_session.json or .git."""
    try:
        cur = start.resolve()
    except OSError:
        return None
    if cur.is_file():
        cur = cur.parent
    while True:
        if (cur / ".blastradius" / "active_session.json").is_file() or (cur / ".git").exists():
            return cur
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent


def _load_session_state(repo_root: Path) -> tuple[set[str], set[str]] | None:
    """Return (queried_files, high_fan_in_files) or None if missing/corrupt."""
    pointer_path = repo_root / ".blastradius" / "active_session.json"
    if not pointer_path.is_file():
        return None
    try:
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        if not isinstance(pointer, dict):
            return None
        rel_sess = str(pointer.get("session_file", "")).strip()
        if not rel_sess:
            return None
        cache_dir = (repo_root / ".blastradius").resolve()
        sess_path = (cache_dir / rel_sess).resolve()
        sess_path.relative_to(cache_dir)
        if not sess_path.is_file():
            return None
        sess = json.loads(sess_path.read_text(encoding="utf-8"))
        if not isinstance(sess, dict):
            return None
    except (OSError, ValueError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    queried = {str(x) for x in sess.get("queried_files", []) if isinstance(x, str)}
    fan_in = {str(x) for x in sess.get("high_fan_in_files", []) if isinstance(x, str)}
    return queried, fan_in


def _to_repo_rel(raw_path: str, repo_root: Path) -> str | None:
    """Convert raw_path to POSIX path inside repo_root if contained."""
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        return None
    p = Path(cleaned)
    if not p.is_absolute():
        p = repo_root / p
    try:
        rel = p.resolve().relative_to(repo_root.resolve())
        return rel.as_posix()
    except (OSError, ValueError):
        return None


def evaluate_hook_payload(
    payload: dict[str, Any], *, cwd: Path | None = None
) -> dict[str, Any] | None:
    """Evaluate a parsed Claude PreToolUse event and return optional advisory hook output."""
    tool_name = str(payload.get("tool_name", ""))
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    base_dir = Path(str(payload.get("cwd") or (cwd or Path.cwd())))

    if tool_name in _FILE_EDIT_TOOLS:
        raw_file = str(tool_input.get("file_path") or tool_input.get("path") or "").strip()
        if not raw_file:
            return None
        if Path(raw_file).suffix.lower() not in _CODE_SUFFIXES:
            return None
        repo_root = _find_repo_root(Path(raw_file) if Path(raw_file).is_absolute() else base_dir)
        if repo_root is None:
            return None
        state = _load_session_state(repo_root)
        if state is None:
            return None
        queried, high_fan_in = state
        rel = _to_repo_rel(raw_file, repo_root)
        if not rel or rel in queried:
            return None
        extra = " (high fan-in shared symbol file)" if rel in high_fan_in else ""
        msg = (
            f"BlastRadius advisory: '{rel}'{extra} has not been checked with "
            f"get_blast_radius in this session. Consider running "
            f"get_blast_radius(filepath='{rel}', ...) before modifying shared symbols."
        )
        return {
            "hookSpecificOutput": {
                "additionalContext": msg,
                "hookEventName": "PreToolUse",
            }
        }

    if tool_name == "Bash":
        cmd = str(tool_input.get("command") or "")
        if not cmd or not _SHELL_MUTATION_RE.search(cmd):
            return None
        tokens = _CODE_TOKEN_RE.findall(cmd)
        if not tokens:
            return None
        repo_root = _find_repo_root(base_dir)
        if repo_root is None:
            return None
        state = _load_session_state(repo_root)
        if state is None:
            return None
        queried, _high_fan_in = state
        unqueried: list[str] = []
        for tok in tokens:
            rel = _to_repo_rel(tok, repo_root)
            if rel and rel not in queried and rel not in unqueried:
                unqueried.append(rel)
        if not unqueried:
            return None
        targets_str = ", ".join(sorted(unqueried))
        msg = (
            f"BlastRadius advisory: shell command appears to mutate {targets_str} "
            "without a prior get_blast_radius check."
        )
        return {
            "hookSpecificOutput": {
                "additionalContext": msg,
                "hookEventName": "PreToolUse",
            }
        }

    return None


def main() -> int:
    """Read Claude PreToolUse JSON from stdin and fail open with exit 0."""
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return 0
        out = evaluate_hook_payload(payload)
        if out is not None:
            sys.stdout.write(json.dumps(out, sort_keys=True) + "\n")
    except Exception:
        # Hook guard must always fail open on unexpected input or state corruption.
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
