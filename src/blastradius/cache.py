"""On-disk per-file AST fact cache keyed by file content hash."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

from blastradius.indexer import (
    Assignment,
    CallSite,
    ContractEndpoint,
    Definition,
    EnvKeyRef,
    FileFacts,
    ImportInfo,
    StateAccess,
    TypeRef,
)

_CACHE_DIR_NAME = ".blastradius"
_CACHE_FILE_NAME = "cache.json"
_CACHE_VERSION = 4
_CALIBRATION_FILE_NAME = "calibration.json"
_CALIBRATION_VERSION = 1
_GITIGNORE_CONTENT = "*\n"

FACTOR_NAMES: tuple[str, ...] = (
    "blast_radius",
    "entry_exposure",
    "hidden_contracts",
    "static_uncertainty",
    "test_coverage",
)
DEFAULT_FACTOR_MAX_POINTS: dict[str, int] = {
    "blast_radius": 35,
    "entry_exposure": 15,
    "hidden_contracts": 20,
    "static_uncertainty": 10,
    "test_coverage": 20,
}
MIN_CALIBRATION_RUNS = 5
_CONFIDENCE_TIERS: tuple[str, ...] = ("direct", "name-match-only", "via-import")


def compute_file_hash(filepath: Path) -> str:
    """Return the SHA-256 hex digest of a file's content."""
    h = hashlib.sha256()
    with filepath.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_cache(repo_root: Path) -> dict[str, Any]:
    """Load cached per-file entries from ``.blastradius/cache.json``."""
    cache_path = repo_root / _CACHE_DIR_NAME / _CACHE_FILE_NAME
    if not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        if data.get("_version") != _CACHE_VERSION:
            return {}
        files = data.get("files")
        return files if isinstance(files, dict) else {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"[blastradius] warning: cannot read cache: {exc}", file=sys.stderr)
        return {}


def _atomic_write_text(target: Path, text: str) -> None:
    """Atomically write text via a same-directory temp file and os.replace."""
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_file.write(text)
            tmp_path = Path(tmp_file.name)
        os.replace(tmp_path, target)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                print(
                    f"[blastradius] warning: cannot clean up temp file {tmp_path.name}: "
                    f"{cleanup_exc}",
                    file=sys.stderr,
                )
        raise


def _ensure_cache_dir(repo_root: Path) -> Path:
    """Create ``.blastradius/`` and its wildcard ``.gitignore`` if absent."""
    cache_dir = repo_root / _CACHE_DIR_NAME
    cache_dir.mkdir(exist_ok=True)
    gitignore = cache_dir / ".gitignore"
    if not gitignore.is_file():
        _atomic_write_text(gitignore, _GITIGNORE_CONTENT)
    return cache_dir


def save_cache(repo_root: Path, file_entries: dict[str, Any]) -> bool:
    """Atomically save cached per-file entries to ``.blastradius/cache.json``.

    Returns True on success, False if the filesystem is read-only or write fails.
    """
    try:
        cache_dir = _ensure_cache_dir(repo_root)
        payload = {"_version": _CACHE_VERSION, "files": file_entries}
        cache_path = cache_dir / _CACHE_FILE_NAME
        _atomic_write_text(cache_path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
        return True
    except OSError as exc:
        print(f"[blastradius] warning: cannot write cache: {exc}", file=sys.stderr)
        return False


def default_calibration_data() -> dict[str, Any]:
    """Return an empty, timestamp-free calibration store."""
    return {
        "_version": _CALIBRATION_VERSION,
        "confidence_stats": {
            tier: {"confirmed_hits": 0, "predicted_count": 0}
            for tier in _CONFIDENCE_TIERS
        },
        "factor_stats": {
            name: {"runs_with_breakage": 0, "triggered_runs": 0}
            for name in FACTOR_NAMES
        },
        "runs_count": 0,
    }


def _normalize_calibration_data(raw: dict[str, Any]) -> dict[str, Any]:
    """Fill any missing factor or confidence keys on a loaded calibration dict."""
    base = default_calibration_data()
    base["runs_count"] = max(0, int(raw.get("runs_count", 0)))

    raw_factors = raw.get("factor_stats")
    if isinstance(raw_factors, dict):
        for name in FACTOR_NAMES:
            entry = raw_factors.get(name)
            if isinstance(entry, dict):
                base["factor_stats"][name] = {
                    "runs_with_breakage": max(0, int(entry.get("runs_with_breakage", 0))),
                    "triggered_runs": max(0, int(entry.get("triggered_runs", 0))),
                }

    raw_conf = raw.get("confidence_stats")
    if isinstance(raw_conf, dict):
        for tier in _CONFIDENCE_TIERS:
            entry = raw_conf.get(tier)
            if isinstance(entry, dict):
                base["confidence_stats"][tier] = {
                    "confirmed_hits": max(0, int(entry.get("confirmed_hits", 0))),
                    "predicted_count": max(0, int(entry.get("predicted_count", 0))),
                }
    return base


def load_calibration(repo_root: Path) -> tuple[dict[str, Any], list[str]]:
    """Load calibration aggregates from ``.blastradius/calibration.json``."""
    cal_path = repo_root / _CACHE_DIR_NAME / _CALIBRATION_FILE_NAME
    if not cal_path.is_file():
        return default_calibration_data(), []
    try:
        data = json.loads(cal_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            msg = "calibration.json is not a JSON object; resetting in memory"
            print(f"[blastradius] warning: {msg}", file=sys.stderr)
            return default_calibration_data(), [msg]
        if data.get("_version") != _CALIBRATION_VERSION:
            msg = "calibration.json version mismatch; resetting in memory"
            print(f"[blastradius] warning: {msg}", file=sys.stderr)
            return default_calibration_data(), [msg]
        return _normalize_calibration_data(data), []
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError, TypeError) as exc:
        msg = f"cannot read calibration: {exc}"
        print(f"[blastradius] warning: {msg}", file=sys.stderr)
        return default_calibration_data(), [msg]


def save_calibration(repo_root: Path, data: dict[str, Any]) -> bool:
    """Atomically save calibration aggregates to ``.blastradius/calibration.json``."""
    try:
        cache_dir = _ensure_cache_dir(repo_root)
        normalized = _normalize_calibration_data(data)
        cal_path = cache_dir / _CALIBRATION_FILE_NAME
        _atomic_write_text(cal_path, json.dumps(normalized, indent=2, sort_keys=True) + "\n")
        return True
    except OSError as exc:
        print(f"[blastradius] warning: cannot write calibration: {exc}", file=sys.stderr)
        return False


def compute_calibration_weights(cal_data: dict[str, Any]) -> tuple[dict[str, int], bool]:
    """Compute bounded factor weights summing to 100 from observed calibration stats."""
    runs_count = int(cal_data.get("runs_count", 0))
    if runs_count < MIN_CALIBRATION_RUNS:
        return dict(DEFAULT_FACTOR_MAX_POINTS), False

    factor_stats = cal_data.get("factor_stats", {})
    raw_weights: dict[str, float] = {}
    for name in FACTOR_NAMES:
        entry = factor_stats.get(name, {}) if isinstance(factor_stats, dict) else {}
        trig = int(entry.get("triggered_runs", 0))
        brk = int(entry.get("runs_with_breakage", 0))
        if trig <= 0:
            mult = 1.0
        else:
            rate = brk / trig
            mult = min(1.5, max(0.5, 0.75 + 0.75 * rate))
        raw_weights[name] = DEFAULT_FACTOR_MAX_POINTS[name] * mult

    total_raw = sum(raw_weights.values())
    if total_raw <= 0:
        return dict(DEFAULT_FACTOR_MAX_POINTS), False

    # Largest-remainder apportionment preserving exact sum == 100 and min >= 1.
    scaled = {name: (raw_weights[name] * 100.0) / total_raw for name in FACTOR_NAMES}
    floored = {name: max(1, int(scaled[name])) for name in FACTOR_NAMES}
    remainder_pts = 100 - sum(floored.values())

    if remainder_pts > 0:
        order = sorted(
            FACTOR_NAMES,
            key=lambda n: (-(scaled[n] - int(scaled[n])), n),
        )
        for idx in range(remainder_pts):
            floored[order[idx % len(order)]] += 1
    elif remainder_pts < 0:
        order = sorted(
            FACTOR_NAMES,
            key=lambda n: ((scaled[n] - int(scaled[n])), n),
        )
        needed = -remainder_pts
        for name in order:
            while needed > 0 and floored[name] > 1:
                floored[name] -= 1
                needed -= 1

    return floored, True


def get_stale_files(
    cached_hashes: dict[str, str],
    current_files: dict[str, str],
) -> tuple[set[str], set[str]]:
    """Compare cached file hashes against current hashes.

    Returns ``(changed_files, deleted_files)`` as sets of POSIX relative paths.
    """
    changed = {
        posix_path
        for posix_path, file_hash in current_files.items()
        if cached_hashes.get(posix_path) != file_hash
    }
    deleted = {
        posix_path
        for posix_path in cached_hashes
        if posix_path not in current_files
    }
    return changed, deleted


def serialize_file_facts(facts: FileFacts) -> dict[str, Any]:
    """Serialize a FileFacts instance to a JSON-compatible dict."""
    return asdict(facts)


def deserialize_file_facts(data: dict[str, Any]) -> FileFacts:
    """Deserialize a dict back to a FileFacts instance."""
    return FileFacts(
        file=str(data["file"]),
        language=str(data.get("language", "python")),
        line_count=int(data.get("line_count", 0)),
        definitions=[Definition(**d) for d in data.get("definitions", [])],
        imports=[
            ImportInfo(
                module=str(i["module"]),
                names=[
                    (str(n[0]), None if n[1] is None else str(n[1]))
                    for n in i["names"]
                ],
                file=str(i["file"]),
                line=int(i["line"]),
                is_from=bool(i["is_from"]),
            )
            for i in data.get("imports", [])
        ],
        calls=[CallSite(**c) for c in data.get("calls", [])],
        type_refs=[TypeRef(**t) for t in data.get("type_refs", [])],
        assignments=[Assignment(**a) for a in data.get("assignments", [])],
        env_refs=[EnvKeyRef(**e) for e in data.get("env_refs", [])],
        state_accesses=[StateAccess(**s) for s in data.get("state_accesses", [])],
        contract_endpoints=[
            ContractEndpoint(**c) for c in data.get("contract_endpoints", [])
        ],
        string_refs=[
            (str(s[0]), int(s[1]), str(s[2]))
            for s in data.get("string_refs", [])
        ],
        exported_names=[str(e) for e in data.get("exported_names", [])],
        default_export=str(data.get("default_export", "")),
        reexports=[
            ImportInfo(
                module=str(i["module"]),
                names=[
                    (str(n[0]), None if n[1] is None else str(n[1]))
                    for n in i["names"]
                ],
                file=str(i["file"]),
                line=int(i["line"]),
                is_from=bool(i["is_from"]),
            )
            for i in data.get("reexports", [])
        ],
        warnings=[str(w) for w in data.get("warnings", [])],
    )


def build_cache_entry(file_hash: str, facts: FileFacts) -> dict[str, Any]:
    """Create a cache entry for a single file."""
    return {
        "hash": file_hash,
        "facts": serialize_file_facts(facts),
    }
