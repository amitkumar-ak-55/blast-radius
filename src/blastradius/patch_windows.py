"""Adaptive shortest-unique symmetric line-window anchors for compact patch context."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class WindowBlock:
    """One merged contiguous source line window."""

    start_line: int
    lines: tuple[str, ...]
    target_lines: tuple[int, ...]
    anchor_unique: bool
    anchor_omitted_reason: str = ""


@dataclass(frozen=True)
class WindowBundle:
    """Adaptive windows and per-target-line uniqueness status for one file."""

    windows: tuple[WindowBlock, ...]
    newline: str
    windows_omitted: int = 0
    site_status: tuple[tuple[int, bool, str], ...] = ()


def _block_occurrences(lines: list[str], block: tuple[str, ...]) -> int:
    width = len(block)
    if width == 0 or width > len(lines):
        return 0
    count = 0
    for idx in range(len(lines) - width + 1):
        if tuple(lines[idx : idx + width]) == block:
            count += 1
            if count > 1:
                return count
    return count


def build_adaptive_windows(
    file_bytes: bytes,
    target_lines: list[int],
    *,
    max_radius: int = 4,
    max_window_chars: int = 1200,
    max_total_chars: int = 8000,
) -> WindowBundle:
    """Build shortest-unique symmetric line windows merged cleanly per file."""
    newline = "\r\n" if b"\r\n" in file_bytes else "\n"
    try:
        text = file_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        unique_targets = sorted(set(target_lines))
        return WindowBundle(
            windows=(),
            newline=newline,
            windows_omitted=len(unique_targets),
            site_status=tuple((ln, False, "decode_error") for ln in unique_targets),
        )

    lines = text.splitlines()
    total_lines = len(lines)
    raw_windows: list[WindowBlock] = []
    status_map: dict[int, tuple[bool, str]] = {}
    omitted = 0

    for ln in sorted(set(target_lines)):
        if ln < 1 or ln > total_lines:
            omitted += 1
            status_map[ln] = (False, "line_out_of_range")
            continue
        single = lines[ln - 1]
        if len(single) + 1 > max_window_chars:
            omitted += 1
            status_map[ln] = (False, "line_too_long")
            continue

        chosen: tuple[int, tuple[str, ...], bool] | None = None
        for radius in range(0, max_radius + 1):
            lo = max(1, ln - radius)
            hi = min(total_lines, ln + radius)
            block = tuple(lines[lo - 1 : hi])
            char_cost = sum(len(s) for s in block) + len(block)
            if radius > 0 and char_cost > max_window_chars:
                break
            occ = _block_occurrences(lines, block)
            chosen = (lo, block, occ == 1)
            if occ == 1:
                break

        if chosen is None:
            chosen = (ln, (single,), _block_occurrences(lines, (single,)) == 1)

        lo, block, is_unique = chosen
        raw_windows.append(
            WindowBlock(
                start_line=lo,
                lines=block,
                target_lines=(ln,),
                anchor_unique=is_unique,
            )
        )
        status_map[ln] = (is_unique, "")

    # Merge overlapping or adjacent windows in line order.
    raw_windows.sort(key=lambda w: (w.start_line, len(w.lines)))
    merged: list[WindowBlock] = []
    for win in raw_windows:
        if not merged:
            merged.append(win)
            continue
        prev = merged[-1]
        prev_end = prev.start_line + len(prev.lines) - 1
        win_end = win.start_line + len(win.lines) - 1
        if win.start_line <= prev_end + 1:
            new_end = max(prev_end, win_end)
            combined_lines = tuple(lines[prev.start_line - 1 : new_end])
            combined_targets = tuple(sorted(set(prev.target_lines) | set(win.target_lines)))
            combined_chars = sum(len(s) for s in combined_lines) + len(combined_lines)
            if combined_chars <= max_window_chars:
                merged[-1] = WindowBlock(
                    start_line=prev.start_line,
                    lines=combined_lines,
                    target_lines=combined_targets,
                    anchor_unique=prev.anchor_unique and win.anchor_unique,
                )
                continue
            win_chars = sum(len(s) for s in win.lines) + len(win.lines)
            if win.start_line == prev_end + 1 and win_chars <= max_window_chars:
                merged.append(win)
                continue
            omitted += len(win.target_lines)
            for t in win.target_lines:
                status_map[t] = (False, "window_too_large")
            continue
        merged.append(win)

    # Enforce max_total_chars across merged windows.
    kept: list[WindowBlock] = []
    used_chars = 0
    for win in merged:
        cost = sum(len(s) for s in win.lines) + len(win.lines) + 20
        if used_chars + cost <= max_total_chars:
            kept.append(win)
            used_chars += cost
        else:
            omitted += len(win.target_lines)
            for t in win.target_lines:
                status_map[t] = (False, "window_too_large")

    site_status = tuple((ln, *status_map[ln]) for ln in sorted(status_map))
    return WindowBundle(
        windows=tuple(kept),
        newline=newline,
        windows_omitted=omitted,
        site_status=site_status,
    )


def build_repo_adaptive_windows(
    repo_root: Path | None,
    sites_by_file: dict[str, list[int]],
    *,
    max_radius: int = 4,
    max_window_chars: int = 1200,
    max_total_chars: int = 8000,
    max_sites: int = 30,
    max_files: int = 15,
) -> tuple[dict[str, list[dict[str, Any]]], dict[tuple[str, int], dict[str, Any]], int]:
    """Build budget-bounded adaptive windows across repo files when eligible."""
    total_sites = sum(len(set(lines)) for lines in sites_by_file.values())
    if (
        repo_root is None
        or total_sites == 0
        or total_sites > max_sites
        or len(sites_by_file) > max_files
    ):
        return {}, {}, total_sites

    root_resolved = repo_root.resolve()
    remaining_chars = max_total_chars
    windows_by_file: dict[str, list[dict[str, Any]]] = {}
    site_meta: dict[tuple[str, int], dict[str, Any]] = {}
    total_omitted = 0

    for rel in sorted(sites_by_file):
        target_lines = sorted(set(sites_by_file[rel]))
        try:
            cand = (repo_root / rel).resolve()
            if not cand.is_relative_to(root_resolved) or not cand.is_file():
                total_omitted += len(target_lines)
                continue
            raw_bytes = cand.read_bytes()
        except OSError:
            total_omitted += len(target_lines)
            continue

        bundle = build_adaptive_windows(
            raw_bytes,
            target_lines,
            max_radius=max_radius,
            max_window_chars=max_window_chars,
            max_total_chars=remaining_chars,
        )
        total_omitted += bundle.windows_omitted
        for ln, is_unique, reason in bundle.site_status:
            meta: dict[str, Any] = {"anchor_unique": is_unique}
            if reason:
                meta["anchor_omitted_reason"] = reason
            site_meta[(rel, ln)] = meta

        if bundle.windows:
            file_blocks: list[dict[str, Any]] = []
            for win in bundle.windows:
                cost = sum(len(s) for s in win.lines) + len(win.lines) + 20
                remaining_chars = max(0, remaining_chars - cost)
                block: dict[str, Any] = {
                    "anchor_unique": win.anchor_unique,
                    "lines": list(win.lines),
                    "start": win.start_line,
                }
                file_blocks.append(block)
            windows_by_file[rel] = file_blocks

    return windows_by_file, site_meta, total_omitted
