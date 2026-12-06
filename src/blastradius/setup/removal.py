"""Manifest-backed, consent-gated uninstall of repository-local BlastRadius files."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

from blastradius.setup.config_files import remove_marker, toml_remove_table
from blastradius.setup.manifest import (
    MANIFEST_REL,
    InstallManifest,
    ManifestEntry,
    manifest_status,
    owned_fragment_present,
    remove_manifest,
    safe_path,
    sha256_file,
)
from blastradius.setup.plan import atomic_write_text
from blastradius.setup.wizard import is_interactive, prompt_consent

_CACHE_FILES = (
    ".blastradius/active_session.json",
    ".blastradius/cache.json",
    ".blastradius/calibration.json",
    ".blastradius/coverage_map.json",
    ".blastradius/git_cochange.json",
)
_CACHE_DIRS = (".blastradius/sessions",)


def _cache_present(repo_root: Path) -> bool:
    return any((repo_root / Path(rel)).exists() for rel in (*_CACHE_FILES, *_CACHE_DIRS))


def _json_remove_path(data: dict[str, Any], dotted: str) -> bool:
    parts = dotted.split(".")
    node: Any = data
    for part in parts[:-1]:
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    if not isinstance(node, dict) or parts[-1] not in node:
        return False
    del node[parts[-1]]
    return True


def _remove_claude_hook(raw: str) -> str:
    data = json.loads(raw)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return raw
    pre_tool = hooks.get("PreToolUse")
    if not isinstance(pre_tool, list):
        return raw
    kept = [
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
    if len(kept) == len(pre_tool):
        return raw
    hooks["PreToolUse"] = kept
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def _json_is_empty_text(text: str) -> bool:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return not data
    return all(
        value in ({}, [], "", None)
        or (isinstance(value, dict) and _json_is_empty_text(json.dumps(value)))
        for value in data.values()
    )


def remove_owned_entry(repo_root: Path, entry: ManifestEntry) -> str:
    """Remove one owned file or fragment, preserving user modifications."""
    path = safe_path(repo_root, entry.path)
    if not path.is_file():
        return "missing"
    if entry.operation == "whole_file":
        if sha256_file(path) == entry.sha256:
            path.unlink()
            return "removed" if entry.kind == "created" else "removed owned update"
        return "kept (modified)"
    if (
        entry.operation == "marker_block"
        and entry.kind == "created"
        and sha256_file(path) == entry.sha256
    ):
        path.unlink()
        return "removed"
    if not owned_fragment_present(repo_root, entry):
        return "missing owned entry"

    raw = path.read_text(encoding="utf-8-sig")
    if entry.operation == "marker_block":
        updated = remove_marker(raw)
    elif entry.operation == "toml_table":
        updated = toml_remove_table(raw)
    elif entry.operation == "claude_hook":
        updated = _remove_claude_hook(raw)
    elif entry.operation == "json_key":
        data = json.loads(raw)
        _json_remove_path(data, entry.anchor)
        updated = json.dumps(data, indent=2, sort_keys=True) + "\n"
    else:
        return "kept (unknown operation)"
    if updated == raw:
        return "unchanged"
    if entry.kind == "created" and (not updated.strip() or _json_is_empty_text(updated)):
        path.unlink()
        return "removed"
    atomic_write_text(path, updated)
    return "updated"


def _entry_action(
    repo_root: Path, entry: ManifestEntry, *, keep_gitignore: bool
) -> str:
    path = repo_root / Path(entry.path)
    if not path.is_file():
        return "missing"
    if entry.path == ".blastradius/.gitignore" and keep_gitignore:
        return "keep (cache retained)"
    if entry.operation == "whole_file":
        return "keep (modified)" if sha256_file(path) != entry.sha256 else "remove"
    if not owned_fragment_present(repo_root, entry):
        return "missing owned entry"
    if sha256_file(path) != entry.sha256:
        return "remove owned entry (keep file)"
    return "remove" if entry.kind == "created" else "remove owned entry"


def _preview(
    manifest: InstallManifest, repo_root: Path, *, remove_cache: bool
) -> list[dict[str, str]]:
    keep_gitignore = not remove_cache and _cache_present(repo_root)
    rows = [
        {
            "action": _entry_action(
                repo_root, entry, keep_gitignore=keep_gitignore
            ),
            "path": entry.path,
        }
        for entry in manifest.entries
    ]
    rows.append({"action": "remove", "path": MANIFEST_REL})
    if remove_cache:
        for rel in (*_CACHE_FILES, *_CACHE_DIRS):
            if (repo_root / Path(rel)).exists():
                rows.append({"action": "remove cache", "path": rel})
    return sorted(rows, key=lambda row: row["path"])


def _print_preview(
    repo_root: Path, rows: list[dict[str, str]], *, file: Any = None
) -> None:
    print(f"BlastRadius uninstall\nProject: {repo_root}\nFiles:", file=file)
    for row in rows:
        print(f"  {row['action']:<20} {row['path']}", file=file)


def _prune_empty(start: Path, repo_root: Path) -> None:
    current = start
    root = repo_root.resolve()
    while current != root and root in current.resolve().parents:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _remove_cache(repo_root: Path) -> list[str]:
    removed: list[str] = []
    for rel in _CACHE_FILES:
        path = repo_root / Path(rel)
        if path.is_file():
            path.unlink()
            removed.append(rel)
            _prune_empty(path.parent, repo_root)
    for rel in _CACHE_DIRS:
        path = repo_root / Path(rel)
        if path.is_dir():
            shutil.rmtree(path)
            removed.append(rel)
            _prune_empty(path.parent, repo_root)
    return sorted(removed)


def run_uninstall(
    repo_root: Path,
    *,
    yes: bool,
    dry_run: bool,
    remove_cache: bool,
    json_output: bool,
) -> int:
    """Preview and remove only manifest-owned files/fragments."""
    manifest, error = manifest_status(repo_root)
    if manifest is None:
        print(f"error: {error}", file=sys.stderr)
        return 1
    rows = _preview(manifest, repo_root, remove_cache=remove_cache)
    payload: dict[str, Any] = {
        "cache_removed": bool(remove_cache),
        "dry_run": dry_run,
        "errors": [],
        "files": rows,
        "repo_root": str(repo_root),
        "status": "planned",
    }
    if dry_run:
        if json_output:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            _print_preview(repo_root, rows)
        return 0
    if not yes:
        if not is_interactive():
            print("error: non-interactive uninstall requires --yes", file=sys.stderr)
            return 2
        if json_output:
            _print_preview(repo_root, rows, file=sys.stderr)
        else:
            _print_preview(repo_root, rows)
        prompt_stream = sys.stderr if json_output else None
        if not prompt_consent("Remove these changes?", stream=prompt_stream):
            return 1

    removed: list[str] = []
    kept: list[str] = []
    errors: list[str] = []
    keep_gitignore = not remove_cache and _cache_present(repo_root)
    for entry in manifest.entries:
        if entry.path == ".blastradius/.gitignore" and keep_gitignore:
            kept.append(entry.path)
            continue
        try:
            outcome = remove_owned_entry(repo_root, entry)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            errors.append(f"{entry.path}: {exc}")
            outcome = "error"
        if outcome.startswith(("keep", "kept")) or outcome in (
            "error",
            "missing",
            "missing owned entry",
            "unchanged",
        ):
            kept.append(entry.path)
        else:
            removed.append(entry.path)
        _prune_empty((repo_root / Path(entry.path)).parent, repo_root)
    if errors:
        kept.append(MANIFEST_REL)
    else:
        try:
            remove_manifest(repo_root)
        except OSError as exc:
            errors.append(f"{MANIFEST_REL}: {exc}")
            kept.append(MANIFEST_REL)
    _prune_empty(repo_root / ".blastradius", repo_root)
    if remove_cache:
        try:
            removed.extend(_remove_cache(repo_root))
        except OSError as exc:
            errors.append(f".blastradius cache: {exc}")
    payload.update(
        {
            "errors": errors,
            "files": rows,
            "kept": sorted(kept),
            "removed": sorted(removed),
            "status": "removed_with_errors" if errors else "removed",
        }
    )
    for message in errors:
        print(f"warning: {message}", file=sys.stderr)
    if json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"BlastRadius uninstalled from {repo_root}.")
        print(f"Removed: {len(removed)} entries; kept: {len(kept)} modified/missing entries.")
        if remove_cache:
            print("Removed the .blastradius cache.")
    return 1 if errors else 0
