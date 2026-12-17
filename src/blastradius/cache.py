"""On-disk per-file AST fact cache keyed by file content hash."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

from blastradius.cache_codec import (
    CACHE_MAGIC,
    compact_serialize_file_facts,
    decode_binary_payload,
    deserialize_compact_file_facts,
    encode_binary_payload,
)
from blastradius.resolved_codec import (
    RESOLVED_MAGIC,
    deserialize_resolved_snapshot,
    serialize_resolved_snapshot,
)
from blastradius.graph import AffectedInfo, TestFileInfo
from blastradius.indexer import FileFacts

if TYPE_CHECKING:
    from blastradius.resolver import ResolutionResult
    from blastradius.service_ownership import OwnershipIndex

_CACHE_DIR_NAME = ".blastradius"
_CACHE_FILE_NAME = "cache.bin"
_RESOLVED_FILE_NAME = "resolved.bin"
_BASELINE_RESOLVED_FILE_NAME = "resolved.head.bin"
_CACHE_VERSION = 12
_CALIBRATION_FILE_NAME = "calibration.json"
_CALIBRATION_VERSION = 1
_ACTIVE_SESSION_FILE_NAME = "active_session.json"
_SESSIONS_DIR_NAME = "sessions"
_SESSION_VERSION = 2
_SESSION_SITE_CAP = 250
_PROCESS_TOKEN = uuid.uuid4().hex
_SESSION_LOCK = Lock()
_SWEPT_SESSION_ROOTS: set[Path] = set()
# The two verifier checks must see the same selected intent, even during concurrent queries.
_SELECTED: ContextVar[tuple[Path, dict[str, Any] | None] | None] = ContextVar(
    "verification_snapshot", default=None
)
_GITIGNORE_CONTENT = "*\n"
_REGISTERED_SESSION_ROOTS: set[Path] = set()
_ATEXIT_REGISTERED = False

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
    """Load cached per-file entries from ``.blastradius/cache.bin`` or ``cache.sqlite``."""
    try:
        cache_path = contained_cache_path(repo_root, _CACHE_FILE_NAME)
        if cache_path.is_file():
            data = decode_binary_payload(cache_path.read_bytes(), CACHE_MAGIC, _CACHE_VERSION)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"[blastradius] warning: cannot read cache: {exc}", file=sys.stderr)
        return {}
    from blastradius.sqlite_cache import LazyFileFactsMap, load_sqlite_index

    idx = load_sqlite_index(repo_root)
    if idx is None:
        return {}
    hashes, warnings_by_file, contract_files, _stale_errors, file_flags, db_path = idx
    lazy = LazyFileFactsMap(
        hashes,
        warnings_by_file,
        db_path,
        contract_files=contract_files,
        file_flags=file_flags,
        repo_root=repo_root,
    )
    try:
        all_facts = lazy.materialize_all()
        if lazy._corrupt_detected:
            return {}
        return {
            p: {"hash": hashes[p], "facts": compact_serialize_file_facts(f)}
            for p, f in all_facts.items()
        }
    finally:
        lazy.close()


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """Atomically write raw bytes via a same-directory temp file and os.replace."""
    for directory in target.parents:
        if directory.name == _CACHE_DIR_NAME:
            contained_cache_path(directory.parent, *target.relative_to(directory).parts)
            break
    tmp_path: Path | None = None
    retry_delays = (0.02, 0.06, 0.18)
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_file.write(data)
            tmp_path = Path(tmp_file.name)
        for attempt in range(len(retry_delays) + 1):
            try:
                os.replace(tmp_path, target)
                break
            except PermissionError:
                if attempt >= len(retry_delays):
                    raise
                time.sleep(retry_delays[attempt])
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


def _atomic_write_text(target: Path, text: str) -> None:
    """Atomically write UTF-8 text via a same-directory temp file and os.replace."""
    _atomic_write_bytes(target, text.encode("utf-8"))


def contained_cache_path(repo_root: Path, *parts: str) -> Path:
    """Reject cache paths that resolve outside the worktree before any I/O."""
    root = repo_root.resolve()
    path = root
    for part in (_CACHE_DIR_NAME, *parts):
        path = path / part
        try:
            resolved = path.resolve()
        except RuntimeError as exc:
            raise OSError("cache path contains a symlink loop") from exc
        if resolved == root or not resolved.is_relative_to(root):
            raise OSError("cache path resolves outside the repository")
    return path


def _ensure_cache_dir(repo_root: Path) -> Path:
    """Create ``.blastradius/`` and its wildcard ``.gitignore`` if absent."""
    gitignore = contained_cache_path(repo_root, ".gitignore")
    cache_dir = gitignore.parent
    cache_dir.mkdir(exist_ok=True)
    if not gitignore.is_file():
        _atomic_write_text(gitignore, _GITIGNORE_CONTENT)
    return cache_dir


def save_cache(repo_root: Path, file_entries: dict[str, Any]) -> bool:
    """Atomically save cached per-file entries to ``.blastradius/cache.bin``.

    Returns True on success, False if the filesystem is read-only or write fails.
    """
    try:
        cache_dir = _ensure_cache_dir(repo_root)
        cache_path = cache_dir / _CACHE_FILE_NAME
        payload = encode_binary_payload(CACHE_MAGIC, _CACHE_VERSION, file_entries)
        _atomic_write_bytes(cache_path, payload)
        return True
    except OSError as exc:
        print(f"[blastradius] warning: cannot write cache: {exc}", file=sys.stderr)
        return False


def load_resolved_snapshot(
    repo_root: Path,
    facts_digest: str,
    config_digest: str,
    *,
    baseline: bool = False,
    return_prebuilt: bool = False,
    skip_edges: bool = False,
) -> Any:
    """Load persisted ``ResolutionResult`` + ``OwnershipIndex`` when digests match."""
    from blastradius.sqlite_cache import load_sqlite_resolved

    slot = "clean_head" if baseline else "latest"
    sq_data = load_sqlite_resolved(repo_root, slot, facts_digest, config_digest)
    if sq_data is not None:
        try:
            if not skip_edges and not sq_data.get("edges"):
                edges_slot = "clean_head_edges" if baseline else "latest_edges"
                ed_data = load_sqlite_resolved(
                    repo_root, edges_slot, f"{facts_digest}:edges", config_digest
                )
                if ed_data is not None and "edges" in ed_data:
                    sq_data["edges"] = ed_data["edges"]
                    if "edge_strings" in ed_data:
                        sq_data["edge_strings"] = ed_data["edge_strings"]
                    if "candidate_targets" in ed_data:
                        sq_data["candidate_targets"] = ed_data["candidate_targets"]
                    if "unresolved_imports" in ed_data:
                        sq_data["unresolved_imports"] = ed_data["unresolved_imports"]
            res_own = deserialize_resolved_snapshot(
                sq_data, facts_digest, config_digest, skip_edges=skip_edges
            )
            if res_own is not None:
                if return_prebuilt:
                    prebuilt = sq_data.get("prebuilt_graph")
                    if isinstance(prebuilt, dict) and "edge_rows" not in prebuilt:
                        ge_slot = "clean_head_graph_edges" if baseline else "latest_graph_edges"
                        ge_digest = f"{facts_digest}:gedges"
                        prebuilt["_lazy_edges_loader"] = (
                            lambda r=repo_root, s=ge_slot, d=ge_digest, c=config_digest: (
                                load_sqlite_resolved(r, s, d, c)
                            )
                        )
                    return res_own[0], res_own[1], prebuilt
                return res_own
        except (KeyError, TypeError, ValueError) as exc:
            print(f"[blastradius] warning: invalid sqlite resolved cache: {exc}", file=sys.stderr)

    try:
        res_path = contained_cache_path(
            repo_root,
            _BASELINE_RESOLVED_FILE_NAME if baseline else _RESOLVED_FILE_NAME,
        )
        if not res_path.is_file():
            return None
        data = decode_binary_payload(res_path.read_bytes(), RESOLVED_MAGIC, _CACHE_VERSION)
        if not isinstance(data, dict):
            return None
        res_own = deserialize_resolved_snapshot(data, facts_digest, config_digest)
        if res_own is not None and return_prebuilt:
            return res_own[0], res_own[1], data.get("prebuilt_graph")
        return res_own
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f"[blastradius] warning: cannot read resolved cache: {exc}", file=sys.stderr)
        return None


def _intern_edges_payload(edges: list[list[Any]]) -> dict[str, Any]:
    """Intern repeated file/key strings in packed edges to cut JSON size."""
    str_to_idx: dict[str, int] = {}
    strings: list[str] = []

    def _intern(val: Any) -> int | Any:
        if not isinstance(val, str) or not val:
            return val
        idx = str_to_idx.get(val)
        if idx is None:
            idx = len(strings)
            str_to_idx[val] = idx
            strings.append(val)
        return idx

    interned: list[list[Any]] = []
    for row in edges:
        r = list(row)
        for pos in (0, 1, 3, 4, 5, 6, 9, 10, 11):
            if pos < len(r):
                r[pos] = _intern(r[pos])
        if len(r) > 7:
            r[7] = ""
        interned.append(r)
    return {"edges": interned, "edge_strings": strings}


def save_resolved_snapshot(
    repo_root: Path,
    facts_digest: str,
    config_digest: str,
    resolution: ResolutionResult,
    ownership: OwnershipIndex,
    *,
    prebuilt_graph: dict[str, Any] | None = None,
) -> bool:
    """Atomically persist compact ``ResolutionResult`` + ``OwnershipIndex`` to ``cache.sqlite``."""
    import lzma
    import zlib
    from blastradius.sqlite_cache import save_sqlite_delta

    try:
        payload = serialize_resolved_snapshot(facts_digest, config_digest, resolution, ownership)
        edges_list = payload.pop("edges", [])
        cand_targets = payload.pop("candidate_targets", {})
        unres_imports = payload.pop("unresolved_imports", {})
        graph_edges_payload: dict[str, Any] | None = None
        if prebuilt_graph is not None:
            pb_copy = dict(prebuilt_graph)
            graph_edges_payload = {
                "file_table": pb_copy.pop("file_table", []),
                "edge_rows": pb_copy.pop("edge_rows", []),
                "candidate_sources": pb_copy.pop("candidate_sources", {}),
            }
            payload["prebuilt_graph"] = pb_copy
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ok = save_sqlite_delta(
            repo_root,
            resolved_slot=("latest", facts_digest, config_digest, zlib.compress(raw, level=9)),
        )
        if ok and graph_edges_payload is not None:
            ge_raw = json.dumps(
                graph_edges_payload, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
            save_sqlite_delta(
                repo_root,
                resolved_slot=(
                    "latest_graph_edges",
                    f"{facts_digest}:gedges",
                    config_digest,
                    lzma.compress(ge_raw, preset=6),
                ),
            )
        if ok and (edges_list or cand_targets or unres_imports):
            ep = _intern_edges_payload(edges_list)
            ep["candidate_targets"] = cand_targets
            ep["unresolved_imports"] = unres_imports
            edges_raw = json.dumps(
                ep, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
            save_sqlite_delta(
                repo_root,
                resolved_slot=(
                    "latest_edges",
                    f"{facts_digest}:edges",
                    config_digest,
                    lzma.compress(edges_raw, preset=6),
                ),
            )
        return ok
    except (OSError, TypeError, ValueError) as exc:
        print(f"[blastradius] warning: cannot write resolved cache: {exc}", file=sys.stderr)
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
    try:
        cal_path = contained_cache_path(repo_root, _CALIBRATION_FILE_NAME)
        if not cal_path.is_file():
            return default_calibration_data(), []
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
    """Serialize a FileFacts instance to a compact JSON-compatible dict."""
    return compact_serialize_file_facts(facts)


def deserialize_file_facts(data: dict[str, Any]) -> FileFacts:
    """Deserialize a dict back to a FileFacts instance."""
    return deserialize_compact_file_facts(data)


def build_cache_entry(
    file_hash: str,
    facts: FileFacts,
    *,
    mtime_ns: int | None = None,
    size: int | None = None,
) -> dict[str, Any]:
    """Create a cache entry for a single file."""
    entry: dict[str, Any] = {
        "hash": file_hash,
        "facts": serialize_file_facts(facts),
    }
    if mtime_ns is not None and size is not None:
        entry["mtime_ns"] = int(mtime_ns)
        entry["size"] = int(size)
    return entry


def _cleanup_all_sessions() -> None:
    """Remove per-PID session files created by this process on exit."""
    pid = os.getpid()
    for root in list(_REGISTERED_SESSION_ROOTS):
        cleanup_session_state(root, pid=pid)


def _pid_is_alive(pid: int) -> bool:
    """Return whether ``pid`` belongs to a live process, conservatively on errors."""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return True
        kernel32 = windll.kernel32
        handle = kernel32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _sweep_dead_sessions_locked(repo_root: Path) -> None:
    """Delete session files from dead processes; never follow the active pointer."""
    sessions_dir = contained_cache_path(repo_root, _SESSIONS_DIR_NAME)
    try:
        entries = list(sessions_dir.glob("session_*.json"))
    except OSError:
        return
    for path in entries:
        try:
            pid = int(path.stem.removeprefix("session_"))
        except ValueError:
            continue
        if not _pid_is_alive(pid):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                print(
                    f"[blastradius] warning: cannot remove stale session file: {exc}",
                    file=sys.stderr,
                )


def sweep_dead_sessions(repo_root: Path) -> None:
    """Run the dead-PID session sweep once per repo per process."""
    root = repo_root.resolve()
    with _SESSION_LOCK:
        if root in _SWEPT_SESSION_ROOTS:
            return
        _SWEPT_SESSION_ROOTS.add(root)
        _sweep_dead_sessions_locked(root)


def cleanup_session_state(repo_root: Path, pid: int | None = None) -> None:
    """Remove the process-scoped session file for repo_root."""
    use_pid = os.getpid() if pid is None else pid
    try:
        _session_file_for_pid(repo_root, use_pid).unlink(missing_ok=True)
    except OSError as exc:
        print(f"[blastradius] warning: cannot clean up session file: {exc}", file=sys.stderr)


def _session_file_for_pid(repo_root: Path, pid: int | None = None) -> Path:
    use_pid = os.getpid() if pid is None else pid
    return contained_cache_path(repo_root, _SESSIONS_DIR_NAME, f"session_{use_pid}.json")


def _session_data(repo_root: Path, pid: int) -> dict[str, Any]:
    identity = {
        "_version": _SESSION_VERSION,
        "pid": pid,
        "session_id": f"{pid}-{_PROCESS_TOKEN}",
        "worktree_root": repo_root.resolve().as_posix(),
    }
    path = _session_file_for_pid(repo_root, pid)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (
                isinstance(data, dict)
                and isinstance(data.get("snapshots"), dict)
                and isinstance(data.get("queried_files"), list)
                and all(data.get(k) == v for k, v in identity.items())
            ):
                return data
        except (OSError, ValueError) as exc:
            print(f"[blastradius] warning: cannot read session state: {exc}", file=sys.stderr)
    return {**identity, "snapshots": {}, "queried_files": [], "high_fan_in_files": []}


def _compact_predicted_site(site: Any) -> list[Any]:
    """Reduce one predicted site to ``[file, line, confidence]`` for session storage."""
    if isinstance(site, dict):
        return [
            str(site.get("file", "")),
            int(site.get("line", 0) or 0),
            str(site.get("confidence", "")),
        ]
    if isinstance(site, (list, tuple)) and len(site) >= 3:
        return [str(site[0]), int(site[1] or 0), str(site[2])]
    return ["", 0, ""]


def record_pre_edit_snapshot(
    repo_root: Path,
    posix_file: str,
    file_hash: str,
    facts: FileFacts,
    *,
    source: str | None = None,
    modified_lines: list[int],
    change_type: str,
    mutation_kind: str,
    target_symbols: list[str],
    predicted_sites: list[Any],
    predicted_tests: list[dict[str, Any]],
    breaking_files: list[str],
    risk_factors: list[dict[str, Any]],
    edit_scope: dict[str, Any] | None = None,
    high_fan_in_files: list[str] | None = None,
    pid: int | None = None,
    total_predicted_sites: int | None = None,
) -> bool:
    """Save the uncapped prediction under its worktree, session and edit intent.

    Predicted sites are stored as compact ``[file, line, confidence]`` tuples and
    capped at ``_SESSION_SITE_CAP`` so a huge blast radius cannot bloat the
    session file; ``total_predicted_sites`` preserves the real count.
    """
    global _ATEXIT_REGISTERED
    use_pid = os.getpid() if pid is None else pid
    try:
        session_path = _session_file_for_pid(repo_root, use_pid)
        pointer_path = contained_cache_path(repo_root, _ACTIVE_SESSION_FILE_NAME)
        _ensure_cache_dir(repo_root)
        session_path.parent.mkdir(exist_ok=True)
        compact_sites = [
            _compact_predicted_site(site)
            for site in predicted_sites[:_SESSION_SITE_CAP]
        ]
        record = {
            "target_file": posix_file,
            "modified_lines": sorted(set(modified_lines)),
            "target_symbols": sorted(target_symbols),
            "sha256": file_hash,
            "change_type": change_type,
            "mutation_kind": mutation_kind,
            "facts": serialize_file_facts(facts),
            "source": source,
            "edit_scope": edit_scope,
            "predicted_sites": compact_sites,
            "total_predicted_sites": (
                len(predicted_sites) if total_predicted_sites is None else total_predicted_sites
            ),
            "predicted_tests": predicted_tests,
            "breaking_files": breaking_files,
            "risk_factors": risk_factors,
        }
        # Dependencies can change between queries even if the target hash is unchanged.
        key = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
        with _SESSION_LOCK:
            root = repo_root.resolve()
            if root not in _SWEPT_SESSION_ROOTS:
                _SWEPT_SESSION_ROOTS.add(root)
                _sweep_dead_sessions_locked(root)
            data = _session_data(repo_root, use_pid)
            data["queried_files"] = sorted(set(data["queried_files"]) | {posix_file})
            if high_fan_in_files is not None:
                data["high_fan_in_files"] = sorted(set(high_fan_in_files))
            data["snapshots"][key] = record
            _atomic_write_text(session_path, json.dumps(data, sort_keys=True) + "\n")
            # The hook uses this advisory pointer. Verification never follows it.
            pointer = {
                "_version": _SESSION_VERSION,
                "pid": use_pid,
                "session_file": f"{_SESSIONS_DIR_NAME}/{session_path.name}",
            }
            _atomic_write_text(pointer_path, json.dumps(pointer, sort_keys=True) + "\n")
            _REGISTERED_SESSION_ROOTS.add(repo_root.resolve())
            if not _ATEXIT_REGISTERED:
                atexit.register(_cleanup_all_sessions)
                _ATEXIT_REGISTERED = True
        return True
    except OSError as exc:
        print(f"[blastradius] warning: cannot write session snapshot: {exc}", file=sys.stderr)
        return False


def _restore_affected_site(site: Any) -> AffectedInfo:
    """Rebuild an ``AffectedInfo`` from a compact tuple or a legacy dict."""
    if isinstance(site, dict):
        return AffectedInfo(**site)
    file = str(site[0]) if len(site) > 0 else ""
    line = int(site[1]) if len(site) > 1 else 0
    confidence = str(site[2]) if len(site) > 2 else "direct"
    return AffectedInfo(
        file=file,
        function=None,
        qualified_name=file,
        line=line,
        depth=1,
        confidence=confidence,
    )


def _select_snapshot(
    repo_root: Path,
    files: set[str],
    lines: list[int] | None,
    pid: int,
    hunk_spans: dict[str, list[tuple[int, int]]] | None = None,
) -> tuple[str, dict[str, Any] | None]:
    try:
        data = _session_data(repo_root, pid)
        matches = [
            snap
            for snap in data["snapshots"].values()
            if snap["target_file"] in files
            and (
                lines is None
                or not set(snap["modified_lines"]).isdisjoint(lines)
            )
        ]
        if hunk_spans is not None:
            matches = [
                snap
                for snap in matches
                if _overlaps_intent(snap, hunk_spans[snap["target_file"]])
            ]
        if len(matches) > 1:
            return "ambiguous", None
        if matches:
            snap = matches[0]
            return "available", {
                **snap,
                "facts": deserialize_file_facts(snap["facts"]),
                "predicted_sites": [
                    _restore_affected_site(s) for s in snap["predicted_sites"]
                ],
                "predicted_tests": [TestFileInfo(**t) for t in snap["predicted_tests"]],
                "breaking_files": list(snap["breaking_files"]),
                "risk_factors": list(snap["risk_factors"]),
            }
    except (KeyError, TypeError, ValueError, OSError) as exc:
        print(f"[blastradius] warning: cannot load pre-edit baseline: {exc}", file=sys.stderr)
    return "unavailable", None


def _overlaps_intent(snap: dict[str, Any], spans: list[tuple[int, int]]) -> bool:
    """Compare diff preimage coordinates with the original target, including deletions."""
    if not spans:  # Whole-file deletion or diff without line information.
        return True
    intervals = [(n, n) for n in snap["modified_lines"]]
    intervals.extend(
        (definition["line_start"], definition["line_end"])
        for definition in snap["facts"].get("definitions", ())
        if definition.get("qualified_name") in snap["target_symbols"]
        and definition.get("kind") != "module"
    )
    return any(a <= end and start <= b for a, b in intervals for start, end in spans)


@contextmanager
def verification_baseline(
    repo_root: Path,
    files: set[str],
    lines: list[int] | None,
    hunk_spans: dict[str, list[tuple[int, int]]] | None,
) -> Iterator[tuple[str, dict[str, Any] | None]]:
    """Pin one selection for metrics, AST reconciliation and containment checks."""
    status, snap = _select_snapshot(repo_root, files, lines, os.getpid(), hunk_spans)
    token = _SELECTED.set((repo_root, snap))
    try:
        yield status, snap
    finally:
        _SELECTED.reset(token)


def load_pre_edit_snapshot(
    repo_root: Path,
    posix_file: str,
    pid: int | None = None,
) -> dict[str, Any] | None:
    """Return only a uniquely identifiable snapshot from this worktree and session."""
    selected = _SELECTED.get()
    if selected is not None and selected[0] == repo_root and pid is None:
        snap = selected[1]
        return snap if snap is not None and snap["target_file"] == posix_file else None
    use_pid = os.getpid() if pid is None else pid
    return _select_snapshot(repo_root, {posix_file}, None, use_pid)[1]
