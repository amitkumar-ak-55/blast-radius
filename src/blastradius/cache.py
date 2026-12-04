"""On-disk per-file AST fact cache keyed by file content hash."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from blastradius.extractors.models import (
    AttrAccessRef,
    BlindSpot,
    FactoryReturn,
    HttpClientCall,
    HttpClientDef,
    JsxPropRef,
    MockRef,
    NextRewrite,
    deserialize_component_prop_spec,
    deserialize_db_table_def,
    deserialize_db_table_ref,
    deserialize_depends_ref,
    deserialize_pydantic_model,
    deserialize_route_declaration,
    deserialize_router_init,
    deserialize_router_mount,
    deserialize_server_action_def,
    deserialize_server_action_ref,
    deserialize_structured_type,
    deserialize_structured_usage,
)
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
_CACHE_VERSION = 9
_CALIBRATION_FILE_NAME = "calibration.json"
_CALIBRATION_VERSION = 1
_ACTIVE_SESSION_FILE_NAME = "active_session.json"
_SESSIONS_DIR_NAME = "sessions"
_SESSION_VERSION = 1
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
    retry_delays = (0.02, 0.06, 0.18)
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
        parse_status=_parse_status_value(data.get("parse_status")),
        parse_error=None if data.get("parse_error") is None else str(data.get("parse_error")),
        depends_refs=[deserialize_depends_ref(d) for d in data.get("depends_refs", [])],
        router_inits=[deserialize_router_init(r) for r in data.get("router_inits", [])],
        router_mounts=[deserialize_router_mount(m) for m in data.get("router_mounts", [])],
        route_declarations=[
            deserialize_route_declaration(rd) for rd in data.get("route_declarations", [])
        ],
        factory_returns=[FactoryReturn(**fr) for fr in data.get("factory_returns", [])],
        pydantic_models=[
            deserialize_pydantic_model(pm) for pm in data.get("pydantic_models", [])
        ],
        attr_accesses=[AttrAccessRef(**a) for a in data.get("attr_accesses", [])],
        db_table_defs=[
            deserialize_db_table_def(d) for d in data.get("db_table_defs", [])
        ],
        db_table_refs=[
            deserialize_db_table_ref(d) for d in data.get("db_table_refs", [])
        ],
        structured_types=[
            deserialize_structured_type(st) for st in data.get("structured_types", [])
        ],
        structured_usages=[
            deserialize_structured_usage(su) for su in data.get("structured_usages", [])
        ],
        is_client_component=bool(data.get("is_client_component", False)),
        is_server_module=bool(data.get("is_server_module", False)),
        has_use_server=bool(data.get("has_use_server", False)),
        app_router_role=str(data.get("app_router_role", "")),
        server_action_defs=[
            deserialize_server_action_def(sd) for sd in data.get("server_action_defs", [])
        ],
        server_action_refs=[
            deserialize_server_action_ref(sr) for sr in data.get("server_action_refs", [])
        ],
        jsx_props=[JsxPropRef(**j) for j in data.get("jsx_props", [])],
        component_props=[
            deserialize_component_prop_spec(cp) for cp in data.get("component_props", [])
        ],
        http_client_defs=[HttpClientDef(**hd) for hd in data.get("http_client_defs", [])],
        http_client_calls=[HttpClientCall(**hc) for hc in data.get("http_client_calls", [])],
        mock_refs=[MockRef(**m) for m in data.get("mock_refs", [])],
        next_rewrites=[NextRewrite(**nr) for nr in data.get("next_rewrites", [])],
        blind_spots=[BlindSpot(**bs) for bs in data.get("blind_spots", [])],
        warnings=[str(w) for w in data.get("warnings", [])],
    )


def _parse_status_value(raw: Any) -> Literal["ok", "parse_error_stale"]:
    return "parse_error_stale" if raw == "parse_error_stale" else "ok"


def build_cache_entry(file_hash: str, facts: FileFacts) -> dict[str, Any]:
    """Create a cache entry for a single file."""
    return {
        "hash": file_hash,
        "facts": serialize_file_facts(facts),
    }


def _cleanup_all_sessions() -> None:
    """Remove per-PID session files created by this process on exit."""
    pid = os.getpid()
    for root in list(_REGISTERED_SESSION_ROOTS):
        cleanup_session_state(root, pid=pid)


def cleanup_session_state(repo_root: Path, pid: int | None = None) -> None:
    """Remove the process-scoped session file for repo_root."""
    use_pid = os.getpid() if pid is None else pid
    session_path = repo_root / _CACHE_DIR_NAME / _SESSIONS_DIR_NAME / f"session_{use_pid}.json"
    try:
        session_path.unlink(missing_ok=True)
    except OSError as exc:
        print(f"[blastradius] warning: cannot clean up session file: {exc}", file=sys.stderr)


def _session_file_for_pid(repo_root: Path, pid: int | None = None) -> Path:
    use_pid = os.getpid() if pid is None else pid
    return repo_root / _CACHE_DIR_NAME / _SESSIONS_DIR_NAME / f"session_{use_pid}.json"


def _load_session_dict(session_path: Path) -> dict[str, Any]:
    if not session_path.is_file():
        return {
            "_version": _SESSION_VERSION,
            "high_fan_in_files": [],
            "pid": os.getpid(),
            "queried_files": [],
            "snapshots": {},
        }
    try:
        raw = json.loads(session_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("_version") == _SESSION_VERSION:
            return raw
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"[blastradius] warning: cannot read session state: {exc}", file=sys.stderr)
    return {
        "_version": _SESSION_VERSION,
        "high_fan_in_files": [],
        "pid": os.getpid(),
        "queried_files": [],
        "snapshots": {},
    }


def record_pre_edit_snapshot(
    repo_root: Path,
    posix_file: str,
    file_hash: str,
    facts: FileFacts,
    *,
    modified_lines: list[int],
    change_type: str,
    mutation_kind: str,
    edit_scope: dict[str, Any] | None = None,
    high_fan_in_files: list[str] | None = None,
    pid: int | None = None,
) -> bool:
    """Persist per-PID pre-edit snapshot and atomic active_session pointer."""
    global _ATEXIT_REGISTERED
    try:
        cache_dir = _ensure_cache_dir(repo_root)
        sessions_dir = cache_dir / _SESSIONS_DIR_NAME
        sessions_dir.mkdir(exist_ok=True)
        use_pid = os.getpid() if pid is None else pid
        session_path = _session_file_for_pid(repo_root, pid=use_pid)
        data = _load_session_dict(session_path)
        data["pid"] = use_pid

        queried = set(data.get("queried_files", []))
        queried.add(posix_file)
        data["queried_files"] = sorted(queried)

        if high_fan_in_files is not None:
            data["high_fan_in_files"] = sorted(set(high_fan_in_files))

        snapshots = data.setdefault("snapshots", {})
        snapshots[posix_file] = {
            "change_type": change_type,
            "edit_scope": edit_scope,
            "facts": serialize_file_facts(facts),
            "modified_lines": sorted(modified_lines),
            "mutation_kind": mutation_kind,
            "sha256": file_hash,
        }
        _atomic_write_text(session_path, json.dumps(data, indent=2, sort_keys=True) + "\n")

        pointer = {
            "_version": _SESSION_VERSION,
            "pid": use_pid,
            "session_file": f"{_SESSIONS_DIR_NAME}/session_{use_pid}.json",
        }
        pointer_path = cache_dir / _ACTIVE_SESSION_FILE_NAME
        _atomic_write_text(pointer_path, json.dumps(pointer, indent=2, sort_keys=True) + "\n")

        _REGISTERED_SESSION_ROOTS.add(repo_root.resolve())
        if not _ATEXIT_REGISTERED:
            atexit.register(_cleanup_all_sessions)
            _ATEXIT_REGISTERED = True
        return True
    except OSError as exc:
        print(f"[blastradius] warning: cannot write session snapshot: {exc}", file=sys.stderr)
        return False


def load_pre_edit_snapshot(
    repo_root: Path,
    posix_file: str,
    pid: int | None = None,
) -> dict[str, Any] | None:
    """Load pre-edit FileFacts snapshot for posix_file from current or active session."""
    cache_dir = (repo_root / _CACHE_DIR_NAME).resolve()
    candidates: list[Path] = [_session_file_for_pid(repo_root, pid=pid)]
    pointer_path = cache_dir / _ACTIVE_SESSION_FILE_NAME
    if pointer_path.is_file():
        try:
            ptr = json.loads(pointer_path.read_text(encoding="utf-8"))
            if isinstance(ptr, dict) and isinstance(ptr.get("session_file"), str):
                target = (cache_dir / ptr["session_file"]).resolve()
                if target.is_relative_to(cache_dir) and target not in candidates:
                    candidates.append(target)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            print(
                f"[blastradius] warning: cannot read active session pointer: {exc}",
                file=sys.stderr,
            )

    for sess_path in candidates:
        if not sess_path.is_file():
            continue
        data = _load_session_dict(sess_path)
        snaps = data.get("snapshots")
        if isinstance(snaps, dict) and posix_file in snaps:
            snap = snaps[posix_file]
            if isinstance(snap, dict) and isinstance(snap.get("facts"), dict):
                try:
                    return {
                        "change_type": str(snap.get("change_type", "signature")),
                        "edit_scope": snap.get("edit_scope"),
                        "facts": deserialize_file_facts(snap["facts"]),
                        "modified_lines": list(snap.get("modified_lines", [])),
                        "mutation_kind": str(snap.get("mutation_kind", "breaking_change")),
                        "sha256": str(snap.get("sha256", "")),
                    }
                except (KeyError, TypeError, ValueError):
                    return None
    return None
