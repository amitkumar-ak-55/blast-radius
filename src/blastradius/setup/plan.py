"""Shared onboarding plan primitives: file changes and atomic writes."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Action = Literal["create", "update", "unchanged"]
Operation = Literal["whole_file", "marker_block", "json_key", "toml_table", "claude_hook"]


@dataclass(frozen=True)
class FileChange:
    """One planned, reversible repository-local file change."""

    path: str
    action: Action
    before: str | None
    after: str | None
    operation: Operation
    owner: str
    anchor: str = ""
    description: str = ""

    @property
    def writes(self) -> bool:
        """Return whether applying this change touches the filesystem."""
        return self.action in ("create", "update")


@dataclass(frozen=True)
class InstallPlan:
    """A complete, inspectable onboarding transaction."""

    repo_root: Path
    clients: tuple[str, ...]
    launcher_command: tuple[str, ...]
    changes: tuple[FileChange, ...]
    warnings: tuple[str, ...] = ()
    manifest_path: str = ".blastradius/install-manifest.json"

    @property
    def writes(self) -> tuple[FileChange, ...]:
        """Return only changes that would create or update a file."""
        return tuple(change for change in self.changes if change.writes)

    @property
    def updated_files(self) -> tuple[str, ...]:
        """Return sorted POSIX paths that would be created or updated."""
        return tuple(sorted(change.path for change in self.writes))


def normalize_newlines(text: str) -> str:
    """Normalize CRLF/CR line endings for stable comparisons and hashes."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def read_text_if_exists(path: Path) -> str | None:
    """Read UTF-8 text (optional BOM), returning None when the file is absent."""
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8-sig")


def repo_relative(path: Path, repo_root: Path) -> str:
    """Return a POSIX path for ``path`` and reject anything outside ``repo_root``."""
    root = repo_root.resolve()
    resolved = path.resolve(strict=False)
    try:
        rel = resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"path escapes repository root: {path}") from exc
    return rel.as_posix()


def make_change(
    repo_root: Path,
    relative_path: str,
    after: str,
    *,
    operation: Operation,
    owner: str,
    anchor: str = "",
    description: str = "",
) -> FileChange:
    """Build a create/update/unchanged change by comparing current and desired text."""
    target = repo_root / Path(relative_path)
    safe_rel = repo_relative(target, repo_root)
    before = read_text_if_exists(target)
    action: Action
    if before is None:
        action = "create"
    elif normalize_newlines(before) == normalize_newlines(after):
        action = "unchanged"
    else:
        action = "update"
    return FileChange(
        path=safe_rel,
        action=action,
        before=before,
        after=after,
        operation=operation,
        owner=owner,
        anchor=anchor,
        description=description,
    )


def atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text via a same-directory temp file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode: int | None = None
    if os.name != "nt" and path.is_file():
        existing_mode = path.stat().st_mode & 0o777
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        if existing_mode is not None:
            os.chmod(tmp_path, existing_mode)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def apply_changes(repo_root: Path, changes: tuple[FileChange, ...]) -> list[str]:
    """Apply only create/update changes, returning their sorted POSIX paths."""
    updated: list[str] = []
    for change in changes:
        if not change.writes:
            continue
        target = repo_root / Path(change.path)
        repo_relative(target, repo_root)
        assert change.after is not None
        atomic_write_text(target, change.after)
        updated.append(change.path)
    return sorted(updated)
