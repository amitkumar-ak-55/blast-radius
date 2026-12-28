"""Pinned Onyx source validation and disposable workspace management."""

from __future__ import annotations

import shutil
import subprocess
import hashlib
import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TARGET_COMMIT = "a1c75742d4ce848e56b1dd95e174aff2ba31cd1e"
_OWNED_TOKENS: dict[Path, str] = {}


def _owner_path(destination: Path) -> Path:
    return destination.with_name(f".{destination.name}.blastradius-owner.json")


def _read_owner(destination: Path) -> dict[str, Any]:
    path = _owner_path(destination)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FileNotFoundError(
            f"workspace ownership record is missing or invalid: {path}"
        ) from exc
    if not isinstance(value, dict) or value.get("destination") != str(destination.resolve()):
        raise PermissionError("workspace ownership does not match destination")
    token = _OWNED_TOKENS.get(destination.resolve())
    expected_hash = hashlib.sha256(token.encode()).hexdigest() if token else None
    if token is None or value.get("ownership_token_sha256") != expected_hash:
        raise PermissionError("workspace ownership token is not held by this attempt")
    return value


def _source_commit(source: Path) -> str:
    try:
        return git_value(source, "rev-parse", "HEAD")
    except (OSError, subprocess.CalledProcessError):
        return "unversioned-source"


def git_value(source: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(source), *args],
        capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def validate_source(source: Path, expected_commit: str = TARGET_COMMIT) -> dict[str, Any]:
    source = source.resolve()
    if not source.is_dir() or not (source / ".git").exists():
        return {
            "status": "BLOCKED",
            "reason": "Onyx source must be a git checkout",
            "source": str(source),
        }
    try:
        commit = git_value(source, "rev-parse", "HEAD")
        dirty = git_value(source, "status", "--porcelain")
    except (OSError, subprocess.CalledProcessError) as exc:
        return {
            "status": "BLOCKED",
            "reason": f"cannot inspect Onyx checkout: {exc}",
            "source": str(source),
        }
    python_files = len(list(source.rglob("*.py")))
    return {
        "status": "PASS" if commit == expected_commit and not dirty else "FAIL",
        "commit": commit,
        "expected_commit": expected_commit,
        "clean": not bool(dirty),
        "python_files": python_files,
        "source": str(source),
    }


def prepare_workspace(source: Path, destination: Path) -> Path:
    if destination.is_symlink():
        raise PermissionError("workspace destination must not be a symlink")
    source = source.resolve()
    destination = destination.resolve()
    if destination.exists():
        raise FileExistsError(f"refusing to reuse workspace: {destination}")
    nested_source = destination.is_relative_to(source) and (source / ".git").exists()
    if destination == source or source.is_relative_to(destination) or nested_source:
        raise ValueError("source and disposable workspace must not contain one another")
    token = secrets.token_hex(32)
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns(".blastradius"))
    source_commit = _source_commit(source)
    owner = {
        "attempt_id": secrets.token_hex(16),
        "ownership_token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "source": str(source),
        "destination": str(destination),
        "source_commit": source_commit,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    owner_path = _owner_path(destination)
    temporary = owner_path.with_suffix(owner_path.suffix + ".tmp")
    temporary.write_text(json.dumps(owner, sort_keys=True), encoding="utf-8")
    temporary.replace(owner_path)
    _OWNED_TOKENS[destination] = token
    if source_commit == TARGET_COMMIT:
        # A copied index retains the original checkout's filesystem metadata.
        # Refresh only that metadata in the newly owned, standalone clone.
        _read_owner(destination)
        git_dir = destination / ".git"
        index = git_dir / "index"
        if (
            not git_dir.is_dir() or git_dir.resolve() != git_dir
            or index.resolve() != index or not index.is_file()
            or (git_dir / "commondir").exists()
            or any(os.environ.get(k) for k in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"))
            or Path(git_value(destination, "rev-parse", "--show-toplevel")).resolve()
            != destination
        ):
            raise ValueError("unsafe disposable Git index")
        git_value(destination, "diff-index", "--cached", "--quiet", TARGET_COMMIT, "--")
        git_value(destination, "-c", "core.fsmonitor=false", "update-index", "--refresh")
        git_value(destination, "diff-index", "--cached", "--quiet", TARGET_COMMIT, "--")
    return destination


def establish_workspace(source: Path, destination: Path, *, preserve_cache: bool = False) -> Path:
    """Create or restore an owned disposable checkout before gate mutations."""
    if destination.exists():
        if not any(destination.iterdir()):
            destination.rmdir()
            return prepare_workspace(source, destination)
        owner = _read_owner(destination.resolve())
        if owner.get("source") != str(source.resolve()):
            raise PermissionError("workspace belongs to a different source")
        if owner.get("source_commit") != _source_commit(source):
            raise ValueError("workspace source commit does not match")
        if not (destination / ".git").exists():
            raise FileExistsError(f"owned workspace is not a git checkout: {destination}")
        if git_value(destination, "status", "--porcelain"):
            raise RuntimeError("owned workspace contains unrecorded mutations")
        cache = destination / ".blastradius"
        if cache.is_symlink():
            raise PermissionError("workspace cache must not be a symlink")
        return destination
    return prepare_workspace(source, destination)


def restore_workspace(repo: Path) -> None:
    _read_owner(repo.resolve())
    if git_value(repo, "status", "--porcelain"):
        raise RuntimeError("refusing broad restoration; use the mutation journal")


def fingerprint(parts: list[Path]) -> str:
    import hashlib

    digest = hashlib.sha256()
    for path in sorted(parts):
        digest.update(path.relative_to(path.parents[len(path.parents) - 1]).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()
