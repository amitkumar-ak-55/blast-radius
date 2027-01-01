"""One-shot staged edit-order brief (``view="plan"``) and MCP-to-hook session dedup."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from blastradius.indexer import read_source_file

STAGE_ORDER: tuple[str, ...] = ("backend", "barrel_shared", "frontend", "tests")

_BARREL_BASENAMES = frozenset({
    "index.ts",
    "index.tsx",
    "index.js",
    "index.jsx",
    "__init__.py",
    "types.ts",
    "types.tsx",
    "models.py",
    "schemas.py",
})


_TEST_ENDINGS = (
    "_test.py",
    ".spec.ts",
    ".spec.tsx",
    ".test.ts",
    ".test.tsx",
    ".spec.js",
    ".test.js",
)


def classify_edit_stage(rel_file: str) -> str:
    """Classify a repo-relative POSIX path into a safe staged edit-order bucket."""
    low = rel_file.lower()
    base = low.rsplit("/", 1)[-1]
    if (
        "/tests/" in low
        or "/test/" in low
        or "/e2e/" in low
        or low.startswith(("tests/", "test/", "e2e/"))
        or base.startswith("test_")
        or base.endswith(_TEST_ENDINGS)
    ):
        return "tests"
    if base in _BARREL_BASENAMES or low.endswith((".prisma", ".d.ts")):
        return "barrel_shared"
    if low.endswith(".py"):
        return "backend"
    return "frontend"


def _conf_rank(conf: str) -> int:
    if conf == "direct":
        return 0
    if conf == "via-import":
        return 1
    return 2


def _read_window(
    repo_root: Path | None,
    rel_file: str,
    line: int,
    *,
    radius: int,
    file_lines_cache: dict[str, list[str] | None],
) -> str:
    if repo_root is None or line < 1:
        return ""
    if rel_file not in file_lines_cache:
        _posix, text, _lines, _w = read_source_file(repo_root / rel_file, repo_root)
        file_lines_cache[rel_file] = text.splitlines() if text is not None else None
    lines = file_lines_cache[rel_file]
    if not lines or line > len(lines):
        return ""
    if radius == 0:
        return lines[line - 1].strip()[:140]
    lo = max(1, line - radius)
    hi = min(len(lines), line + radius)
    return "\n".join(f"{ln}: {lines[ln - 1].rstrip()[:140]}" for ln in range(lo, hi + 1))


def _site_to_dict(site: Any) -> dict[str, Any]:
    if isinstance(site, dict):
        return {
            "file": str(site.get("file", "")),
            "line": int(site.get("line", 0)),
            "symbol": str(site.get("qualified_name") or site.get("symbol") or ""),
            "confidence": str(site.get("confidence", "name-match-only")),
            "snippet": str(site.get("snippet", "")),
        }
    return {
        "file": str(getattr(site, "file", "")),
        "line": int(getattr(site, "line", 0)),
        "symbol": str(getattr(site, "qualified_name", "") or getattr(site, "symbol", "")),
        "confidence": str(getattr(site, "confidence", "name-match-only")),
        "snippet": str(getattr(site, "snippet", "")),
    }


def _site_sort_key(x: dict[str, Any]) -> tuple[int, int, str]:
    return (_conf_rank(str(x["confidence"])), int(x["line"]), str(x["symbol"]))


def _render_edit_order(
    sites: list[dict[str, Any]],
    mode: str,
    repo_root: Path | None,
    file_lines_cache: dict[str, list[str] | None],
) -> list[dict[str, Any]]:
    by_stage: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for s in sites:
        st = classify_edit_stage(s["file"])
        entry: dict[str, Any] = {
            "line": s["line"],
            "symbol": s["symbol"],
            "confidence": s["confidence"],
        }
        if mode == "window":
            snip = _read_window(
                repo_root, s["file"], s["line"], radius=1, file_lines_cache=file_lines_cache
            ) or s["snippet"].strip()[:140]
            if snip:
                entry["snippet"] = snip
        elif mode == "one_line":
            snip = (
                s["snippet"].strip().splitlines()[0][:140]
                if s["snippet"].strip()
                else _read_window(
                    repo_root, s["file"], s["line"], radius=0, file_lines_cache=file_lines_cache
                )
            )
            if snip:
                entry["snippet"] = snip
        by_stage.setdefault(st, {}).setdefault(s["file"], []).append(entry)

    edit_order: list[dict[str, Any]] = []
    for st in STAGE_ORDER:
        fmap = by_stage.get(st)
        if not fmap:
            continue
        files_list: list[dict[str, Any]] = []
        for f in sorted(fmap):
            site_items: list[dict[str, Any]] = fmap[f]
            files_list.append({"file": f, "sites": sorted(site_items, key=_site_sort_key)})
        edit_order.append({"stage": st, "files": files_list})
    return edit_order


def _round_robin_sites(sites: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order sites fairly per-file within each confidence tier to prevent starvation."""
    ordered: list[dict[str, Any]] = []
    for conf in ("direct", "via-import", "name-match-only"):
        by_file: dict[str, list[dict[str, Any]]] = {}
        for s in sites:
            if s["confidence"] == conf:
                by_file.setdefault(s["file"], []).append(s)
        if not by_file:
            continue
        file_keys = sorted(by_file)
        idx = 0
        while True:
            added = False
            for f in file_keys:
                bucket = by_file[f]
                if idx < len(bucket):
                    ordered.append(bucket[idx])
                    added = True
            if not added:
                break
            idx += 1
    return ordered


def build_plan_payload(
    result: dict[str, Any],
    repo_root: Path | None,
    indexed_files: int,
    *,
    max_tokens: int | None = None,
    affected_objs: list[Any] | None = None,
) -> tuple[dict[str, Any], bool, int]:
    """Build adaptive ``plan`` payload plus ``(truncated, omitted_direct_sites)``."""
    raw_sites = affected_objs if affected_objs is not None else result.get("affected", [])
    dedup: dict[tuple[str, int], dict[str, Any]] = {}
    for s in raw_sites:
        if s is None:
            continue
        d = _site_to_dict(s)
        key = (d["file"], d["line"])
        prev = dedup.get(key)
        if prev is None or _conf_rank(d["confidence"]) < _conf_rank(prev["confidence"]):
            dedup[key] = d
    norm_sites = sorted(
        dedup.values(),
        key=lambda s: (_conf_rank(s["confidence"]), s["file"], s["line"], s["symbol"]),
    )

    direct_cnt = sum(1 for s in norm_sites if s["confidence"] == "direct")
    via_cnt = sum(1 for s in norm_sites if s["confidence"] == "via-import")
    name_cnt = sum(1 for s in norm_sites if s["confidence"] == "name-match-only")
    if direct_cnt + via_cnt > 0:
        plan_sites = [s for s in norm_sites if s["confidence"] in ("direct", "via-import")]
    else:
        plan_sites = norm_sites[:5]
    n_sites = len(plan_sites)

    modes: list[str]
    if n_sites <= 10:
        modes = ["window", "one_line", "location"]
    elif n_sites <= 25:
        modes = ["one_line", "location"]
    else:
        modes = ["location"]

    file_lines_cache: dict[str, list[str] | None] = {}
    chosen_mode = modes[-1]
    edit_order: list[dict[str, Any]] = []
    omitted_direct = 0
    omitted_overflow = (
        name_cnt if (direct_cnt + via_cnt > 0) else max(0, name_cnt - len(plan_sites))
    )

    for m in modes:
        chosen_mode = m
        edit_order = _render_edit_order(plan_sites, m, repo_root, file_lines_cache)
        if max_tokens is None:
            break
        est_tokens = len(json.dumps(edit_order, separators=(",", ":"))) // 4
        if est_tokens <= max(200, int(max_tokens * 0.75)):
            break

    if max_tokens is not None and plan_sites:
        budget_chars = max(800, int(max_tokens * 0.75) * 4)
        direct_budget_chars = max(budget_chars, max_tokens * 4)
        cur_chars = len(json.dumps(edit_order, separators=(",", ":")))
        if cur_chars > budget_chars:
            direct_only = [s for s in plan_sites if s["confidence"] == "direct"]
            non_direct = [s for s in plan_sites if s["confidence"] != "direct"]
            kept_non_direct = _round_robin_sites(non_direct)
            kept = direct_only + kept_non_direct
            # Phase 1: trim non-direct overflow first to fit budget_chars.
            while kept_non_direct and cur_chars > budget_chars:
                step = max(1, len(kept_non_direct) // 5)
                dropped = kept_non_direct[-step:]
                kept_non_direct = kept_non_direct[:-step]
                omitted_overflow += len(dropped)
                kept = direct_only + kept_non_direct
                edit_order = _render_edit_order(kept, "location", repo_root, file_lines_cache)
                cur_chars = len(json.dumps(edit_order, separators=(",", ":")))
            # Phase 2: only trim direct sites if direct-only exceeds direct_budget_chars.
            if not kept_non_direct and cur_chars > direct_budget_chars and len(direct_only) > 1:
                kept = _round_robin_sites(direct_only)
                while len(kept) > 1 and cur_chars > direct_budget_chars:
                    step = max(1, len(kept) // 5)
                    dropped = kept[-step:]
                    kept = kept[:-step]
                    omitted_direct += len(dropped)
                    edit_order = _render_edit_order(kept, "location", repo_root, file_lines_cache)
                    cur_chars = len(json.dumps(edit_order, separators=(",", ":")))

    direct_callers_complete = omitted_direct == 0
    truncated = not direct_callers_complete

    scan_summary = {
        "indexed_files": indexed_files,
        "direct": direct_cnt,
        "via_import": via_cnt,
        "name_match_only": name_cnt,
        "test_files": len(result.get("test_files", [])),
        "blind_spots": len(result.get("blind_spots", [])),
        "snippet_mode": chosen_mode,
        "direct_callers_complete": direct_callers_complete,
        "overflow_omitted_count": omitted_overflow,
        "coverage_note": (
            f"Static AST/import/contract scan across {indexed_files} indexed code files "
            "(.py/.ts/.tsx/.js/.jsx/.prisma); non-code files (.json/.yaml/.md) and "
            "dynamic/interpolated strings are not indexed."
        ),
    }
    return {"edit_order": edit_order, "scan_summary": scan_summary}, truncated, omitted_direct


def record_mcp_seen_symbols(repo_root: Path, target_file: str, symbols: list[str]) -> None:
    """Record recently MCP-queried ``(target_file, symbol)`` pairs for PreToolUse dedup."""
    if not symbols:
        return
    cache_dir = repo_root / ".blastradius"
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        gi = cache_dir / ".gitignore"
        if not gi.exists():
            gi.write_text("*\n", encoding="utf-8")
        seen_path = cache_dir / "pre_edit_seen.json"
        existing: list[str] = []
        if seen_path.is_file():
            try:
                loaded = json.loads(seen_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    existing = [str(x) for x in loaded]
            except (OSError, ValueError):
                existing = []
        seen_set = set(existing)
        for sym in symbols:
            key = f"{target_file}::{sym}"
            if key not in seen_set:
                existing.append(key)
                seen_set.add(key)
        existing = existing[-200:]
        fd, tmp = tempfile.mkstemp(dir=str(cache_dir), prefix=".seen_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(existing, fh)
            os.replace(tmp, seen_path)
        except OSError:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except OSError:
        return
