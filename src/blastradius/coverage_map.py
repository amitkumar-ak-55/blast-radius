"""Passive symbol-keyed runtime coverage cache and test-list merger."""

from __future__ import annotations

import json
import os
import sys
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from blastradius.cache import _atomic_write_text, _ensure_cache_dir, compute_file_hash
from blastradius.coverage_parsers import (
    parse_istanbul_report,
    parse_python_sqlite_coverage,
    parse_v8_report,
)
from blastradius.graph import CONFIDENCE_ORDER, BlastGraph, TestFileInfo, is_test_file
from blastradius.identity import DeclarationIndex
from blastradius.indexer import FileFacts

_COV_MAP_VERSION = 2
_COV_MAP_CACHE_FILE = "coverage_map.json"


def _discover_coverage_artifacts(repo_root: Path) -> list[Path]:
    """Locate existing Python SQLite or JS/TS JSON coverage artifacts inside repo_root."""
    artifacts: list[Path] = []
    py_cov = repo_root / ".coverage"
    if py_cov.is_file():
        artifacts.append(py_cov)

    cov_dir = repo_root / "coverage"
    if cov_dir.is_dir():
        for root_dir, _dirs, files in os.walk(cov_dir, followlinks=False):
            for fname in sorted(files):
                if fname.endswith(".json"):
                    artifacts.append(Path(root_dir) / fname)

    v8_env = os.environ.get("NODE_V8_COVERAGE", "").strip()
    if v8_env:
        v8_dir = Path(v8_env).expanduser()
        if not v8_dir.is_absolute():
            v8_dir = repo_root / v8_dir
        try:
            resolved_v8 = v8_dir.resolve()
            resolved_v8.relative_to(repo_root.resolve())
        except (OSError, ValueError):
            resolved_v8 = None
        if resolved_v8 is not None and resolved_v8.is_dir():
            for v8_file in sorted(resolved_v8.glob("*.json")):
                artifacts.append(v8_file)

    blastradius_v8 = repo_root / ".blastradius" / "v8-coverage"
    if blastradius_v8.is_dir():
        for v8_file in sorted(blastradius_v8.glob("*.json")):
            artifacts.append(v8_file)

    seen: set[Path] = set()
    unique: list[Path] = []
    for p in artifacts:
        rp = p.resolve()
        if rp not in seen and rp.is_file():
            seen.add(rp)
            unique.append(rp)
    return unique


def _load_cached_cov_map(cache_path: Path) -> dict[str, Any] | None:
    if not cache_path.is_file():
        return None
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("_version") == _COV_MAP_VERSION:
            return raw
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return None


def _prune_cached_entries(
    files_block: Any,
    valid_symbols: dict[str, set[str]],
    repo_root: Path,
) -> dict[str, dict[str, list[str]]]:
    """Reuse symbol-keyed entries while pruning symbols or test files that no longer exist."""
    if not isinstance(files_block, dict):
        return {}
    kept: dict[str, dict[str, list[str]]] = {}
    for src_file, entry in files_block.items():
        if not isinstance(entry, dict) or src_file not in valid_symbols:
            continue
        syms = entry.get("symbols", {})
        if not isinstance(syms, dict):
            continue
        filtered = {
            qname: sorted(str(t) for t in tlist if (repo_root / str(t)).is_file())
            for qname, tlist in syms.items()
            if qname in valid_symbols[src_file] and isinstance(tlist, list)
        }
        filtered = {k: v for k, v in filtered.items() if v}
        if filtered:
            kept[src_file] = filtered
    return kept


def load_or_build_coverage_map(
    repo_root: Path,
    file_facts: Mapping[str, FileFacts],
) -> dict[str, dict[str, list[str]]]:
    """Load cached symbol-keyed coverage map or ingest fresh coverage artifacts.

    Survives unrelated line shifts by keying on ``SymbolDef.qualified_name`` once captured
    from a non-stale coverage run, while evicting entries whose coverage artifact changed,
    was deleted, became older than the source file before capture, or whose symbol vanished.
    """
    cache_path = repo_root / ".blastradius" / _COV_MAP_CACHE_FILE
    artifacts = _discover_coverage_artifacts(repo_root)
    if not artifacts:
        if cache_path.is_file():
            try:
                cache_path.unlink(missing_ok=True)
            except OSError:
                pass
        return {}

    cached = _load_cached_cov_map(cache_path)

    known_test_files = {f for f in file_facts if is_test_file(f)}
    src_mtimes: dict[str, float] = {}
    valid_symbols: dict[str, set[str]] = {}
    identity = DeclarationIndex(file_facts)
    for posix_file, facts in file_facts.items():
        valid_symbols[posix_file] = {
            identity.key_for(posix_file, d.qualified_name) or d.qualified_name
            for d in facts.definitions
            if d.kind != "module"
        }
        try:
            src_mtimes[posix_file] = (repo_root / posix_file).stat().st_mtime
        except OSError:
            src_mtimes[posix_file] = 0.0

    current_sources: dict[str, dict[str, Any]] = {}
    for art in artifacts:
        try:
            st = art.stat()
            rel = art.resolve().relative_to(repo_root.resolve()).as_posix()
            current_sources[rel] = {
                "mtime": round(st.st_mtime, 6),
                "sha256": compute_file_hash(art),
            }
        except (OSError, ValueError):
            continue

    if not current_sources:
        try:
            cache_path.unlink(missing_ok=True)
        except OSError:
            pass
        return {}

    if cached is not None and cached.get("sources") == current_sources:
        return _prune_cached_entries(cached.get("files"), valid_symbols, repo_root)

    facts_dict = file_facts if isinstance(file_facts, dict) else dict(file_facts)
    merged: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for art in artifacts:
        try:
            cov_mtime = art.stat().st_mtime
        except OSError:
            continue
        if art.name == ".coverage":
            parsed = parse_python_sqlite_coverage(
                art, cov_mtime, repo_root, facts_dict, known_test_files, src_mtimes
            )
        else:
            try:
                payload = json.loads(art.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            if "result" in payload:
                parsed = parse_v8_report(
                    payload, cov_mtime, repo_root, facts_dict, known_test_files, src_mtimes
                )
            else:
                parsed = parse_istanbul_report(
                    payload, cov_mtime, repo_root, facts_dict, known_test_files, src_mtimes
                )
        for src_file, sym_dict in parsed.items():
            for qname, tset in sym_dict.items():
                symbol_key = identity.key_for(src_file, qname) or qname
                merged[src_file][symbol_key].update(tset)

    out_files: dict[str, dict[str, Any]] = {}
    clean_map: dict[str, dict[str, list[str]]] = {}
    for src_file in sorted(merged):
        sym_entries = {
            qname: sorted(merged[src_file][qname])
            for qname in sorted(merged[src_file])
            if qname in valid_symbols.get(src_file, set()) and merged[src_file][qname]
        }
        if sym_entries:
            src_hash = ""
            try:
                src_hash = compute_file_hash(repo_root / src_file)
            except OSError:
                pass
            out_files[src_file] = {"file_sha256": src_hash, "symbols": sym_entries}
            clean_map[src_file] = sym_entries

    payload_cache = {
        "_version": _COV_MAP_VERSION,
        "files": out_files,
        "sources": current_sources,
    }
    try:
        cache_dir = _ensure_cache_dir(repo_root)
        _atomic_write_text(
            cache_dir / _COV_MAP_CACHE_FILE,
            json.dumps(payload_cache, indent=2, sort_keys=True) + "\n",
        )
    except OSError as exc:
        print(f"[blastradius] warning: cannot write coverage_map cache: {exc}", file=sys.stderr)
    return clean_map


def merge_runtime_coverage_tests(
    repo_root: Path,
    file_facts: Mapping[str, FileFacts],
    source_symbols: list[str],
    affected_symbols: list[str],
    existing_tests: list[TestFileInfo],
    graph: BlastGraph | None = None,
) -> list[TestFileInfo]:
    """Merge runtime coverage test files into ``test_files`` tagged with ``runtime_coverage``."""
    cov_map = load_or_build_coverage_map(repo_root, file_facts)
    if not cov_map:
        return existing_tests

    def _canonical(symbol: str) -> str:
        if graph is not None:
            key = graph.key_for_symbol(symbol)
            if key:
                return key
        return symbol

    target_set = {_canonical(symbol) for symbol in source_symbols}
    affected_set = {_canonical(symbol) for symbol in affected_symbols}
    by_test: dict[str, tuple[str, set[str]]] = {}

    for sym_dict in cov_map.values():
        for qname, test_paths in sym_dict.items():
            if qname not in target_set and qname not in affected_set:
                continue
            conf = "direct" if qname in target_set else "via-import"
            node_id = graph.node_for_key(qname) if graph is not None else None
            display = graph.display_name(node_id or qname) if graph is not None else qname
            short = display.rsplit(".", 1)[-1]
            for tf in test_paths:
                prev = by_test.get(tf)
                if prev is None:
                    by_test[tf] = (conf, {short})
                else:
                    best_conf = "direct" if ("direct" in (prev[0], conf)) else "via-import"
                    by_test[tf] = (best_conf, prev[1] | {short})

    if not by_test:
        return existing_tests

    merged_by_file: dict[str, dict[str, Any]] = {}
    for item in existing_tests:
        merged_by_file[item.file] = {
            "confidence": item.confidence,
            "file": item.file,
            "references": set(item.references),
            "source": item.source,
        }

    for tf, (rt_conf, refs) in by_test.items():
        if tf in merged_by_file:
            cur = merged_by_file[tf]
            cur["references"].update(refs)
            if cur["source"] == "static_graph":
                cur["source"] = "static_graph+runtime_coverage"
            if CONFIDENCE_ORDER.get(rt_conf, 99) < CONFIDENCE_ORDER.get(cur["confidence"], 99):
                cur["confidence"] = rt_conf
        else:
            merged_by_file[tf] = {
                "confidence": rt_conf,
                "file": tf,
                "references": set(refs),
                "source": "runtime_coverage",
            }

    out = [
        TestFileInfo(
            file=entry["file"],
            references=sorted(entry["references"]),
            confidence=entry["confidence"],
            source=entry["source"],
        )
        for entry in merged_by_file.values()
    ]
    out.sort(key=lambda t: (CONFIDENCE_ORDER.get(t.confidence, 99), t.file))
    return out
