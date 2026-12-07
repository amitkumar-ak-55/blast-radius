"""Shared contained config-file reader.

Provides a single, reusable helper that safely reads repository-contained
configuration files.  Every path (both the repository root and the candidate
file) is resolved via ``Path.resolve()`` *before* any I/O, so file symlinks
and directory junctions that escape ``repo_root`` are rejected before reading.
"""

from __future__ import annotations

from pathlib import Path

# Maximum config-file size that will be read (1 MiB).
MAX_CONFIG_BYTES = 1_048_576


def read_contained_config_bytes(
    repo_root: Path,
    candidate: Path,
    *,
    max_bytes: int = MAX_CONFIG_BYTES,
) -> tuple[bytes | None, str | None]:
    """Read a repository-contained config file's bytes.

    Returns ``(data, None)`` on success or ``(None, reason)`` when the file
    cannot be read.  Reasons are ``"outside_repo"`` (the resolved candidate
    escapes the resolved repo root) or ``"oversized"`` (the resolved file
    exceeds ``max_bytes``).  I/O and decode errors are reported as
    ``"unreadable"``.

    Both ``repo_root`` and ``candidate`` are resolved via ``Path.resolve()``
    before containment is checked, so symlinked config files and directory
    junctions that point outside the repository are rejected *before* reading.
    """
    try:
        root_resolved = repo_root.resolve()
        cand_resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return None, "unreadable"

    try:
        if not cand_resolved.is_relative_to(root_resolved):
            return None, "outside_repo"
    except (AttributeError, RuntimeError):
        # Older Pythons without Path.is_relative_to fall back to a manual
        # containment check.
        try:
            cand_resolved.relative_to(root_resolved)
        except ValueError:
            return None, "outside_repo"

    try:
        size = cand_resolved.stat().st_size
    except OSError:
        return None, "unreadable"

    if size > max_bytes:
        return None, "oversized"

    try:
        return cand_resolved.read_bytes(), None
    except OSError:
        return None, "unreadable"
