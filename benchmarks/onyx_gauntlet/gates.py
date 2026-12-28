"""Gate implementations shared by the permanent runner."""

from __future__ import annotations

import sys
import shutil
import subprocess
import tempfile
import time
import os
from functools import partial
from pathlib import Path
from typing import Any

from .graph_checks import diagnostic_command, valid_rows, warm_valid
from .measurements import run_json_process
from .gate_adapters import (
    gate_compact,
    gate_integrity,
    gate_http,
    gate_jsx,
    gate_python_change,
    gate_traps,
)
from .gate_history import gate_history
from .gate_slice import gate_python_slice
from .storage_lifecycle import run_lifecycle
from .gate_special import (
    gate_config,
    gate_mcp,
    gate_n_minus_one,
    gate_wrappers,
)


_REQUIRED_FILES: dict[str, tuple[str, ...]] = {
    "1": ("backend/onyx/utils/datetime.py", "web/src/components/PageSelector.tsx"),
    "2": ("backend/onyx/utils/datetime.py",),
    "3": ("backend/onyx/utils/datetime.py",),
    "4": ("backend/onyx/utils/datetime.py",),
    "5": ("backend/onyx/utils/datetime.py",),
    "6": ("backend/onyx/utils/datetime.py",),
    "7": ("backend/onyx/utils/datetime.py",),
    "8": ("backend/onyx",),
    "9": ("backend/onyx/utils/datetime.py",),
    "10": ("web/src/components/PageSelector.tsx",),
    "11": ("backend/onyx/server/pat/api.py",),
    "12": ("backend/onyx",),
    "13": ("backend/onyx/utils/datetime.py",),
    "14": ("backend/onyx/server/playground.py", "backend/onyx/server/manage/sso/api.py"),
    "15": ("web/tsconfig.json",),
    "16": ("backend/onyx/utils/datetime.py",),
    "17": ("backend/onyx/utils/datetime.py",),
}


def validate_gate_capability(
    repo: Path, gate_id: str, manifest: dict[str, Any], workspace: Path | None = None
) -> dict[str, Any]:
    """Validate a gate can run without mutating the source or certifying it."""
    errors: list[str] = []
    if gate_id not in {str(index) for index in range(1, 18)}:
        errors.append(f"unsupported gate adapter: {gate_id}")
    gate = manifest.get("gates", {}).get(gate_id)
    if not isinstance(gate, dict):
        errors.append(f"manifest has no complete entry for gate {gate_id}")
    elif "title" not in gate or "depends_on" not in gate:
        errors.append(f"manifest entry for gate {gate_id} is incomplete")
    if gate_id in _REQUIRED_FILES and repo.is_dir():
        for relative in _REQUIRED_FILES[gate_id]:
            path = repo / relative
            if not path.is_file() and not path.is_dir():
                errors.append(f"required fixture is missing: {relative}")
    elif not repo.is_dir():
        errors.append(f"workspace is missing: {repo}")
    if repo.is_dir() and not (repo / ".git").exists():
        errors.append("workspace must be a git checkout")
    adapter = _ADAPTERS.get(gate_id)
    if adapter is run_gate or not callable(adapter):
        errors.append(f"adapter registration is not callable: {gate_id}")
    if workspace is not None and workspace.exists() and not workspace.is_dir():
        errors.append(f"workspace path is not a directory: {workspace}")
    elif workspace is not None and not workspace.parent.exists():
        errors.append(f"workspace parent is unavailable: {workspace.parent}")
    if not sys.executable or not os.path.isfile(sys.executable):
        errors.append("configured Python executable is unavailable")
    if gate_id == "12" and repo.is_dir():
        historical_source = Path(os.environ.get(
            "BLASTRADIUS_HISTORICAL_OBJECT_REPO", str(repo)
        )).resolve()
        git_dir = historical_source / ".git"
        if not git_dir.exists():
            errors.append("historical replay requires a git checkout or acquisition strategy")
        else:
            for commit in ("c39ecb73", "9da4631e", "d987e3b4"):
                probe = subprocess.run(
                    [
                        "git", "-c", f"safe.directory={historical_source}",
                        "-C", str(historical_source),
                     "cat-file", "-e", f"{commit}^{{commit}}"],
                    capture_output=True, check=False,
                )
                if probe.returncode != 0:
                    errors.append(f"historical object unavailable: {commit}")
    return {"valid": not errors, "gate": gate_id, "errors": errors}


def _graph_command(repo: Path, *, include_counts: bool = False) -> list[str]:
    counts = (
        ", 'nodes':g.snapshot_node_count, 'edges':g.canonical_edge_count, "
        "'canonical_edges':g.canonical_edge_count, 'expanded_edges':g.expanded_edge_count"
        if include_counts else ""
    )
    code = (
        "import json,time; from pathlib import Path; "
        "from blastradius.snapshot_service import ensure_graph_state; "
        f"t=time.perf_counter(); g,w,s=ensure_graph_state(Path(r'{repo}'), persist_cache=True); "
        "print(json.dumps({'wall_s':time.perf_counter()-t,'warnings':len(w),'stale':len(s)"
        f"{counts}}}))"
    )
    return [sys.executable, "-c", code]


def _cli_command(repo: Path) -> list[str]:
    return [sys.executable, "-m", "blastradius", "check", "--repo", str(repo), "--json"]


def _cold_copy(repo: Path, root: Path) -> Path:
    destination = root / f"cold_{time.time_ns()}"
    shutil.copytree(repo, destination, ignore=shutil.ignore_patterns(".blastradius"))
    return destination


def _signature_valid(payload: dict[str, Any], edits: int = 0) -> bool:
    """The prepended edits shift the producer-local call two lines each."""
    producer = "backend/onyx/utils/datetime.py"
    findings = payload.get("findings")
    if payload.get("overall_status") != "confirmed_break" or not isinstance(findings, list):
        return False
    sites = set()
    for finding in findings:
        if not isinstance(finding, dict):
            return False
        if finding.get("status") != "confirmed_break":
            continue
        evidence = finding.get("evidence")
        if (
            not isinstance(evidence, dict)
            or evidence.get("function") != "datetime_to_utc"
            or evidence.get("producer_file") != producer
            or finding.get("kind") != "python_signature"
            or "missing required argument 'tz_name'" not in str(finding.get("reason"))
            or not isinstance(finding.get("file"), str)
            or not isinstance(finding.get("line"), int)
        ):
            return False
        site = (finding["file"], finding["line"])
        if site in sites:
            return False
        sites.add(site)
    return (
        len(sites) == 56 and len({file for file, _ in sites}) == 30
        and (producer, 26 + edits * 2) in sites
    )


def _release_parent_graph(repo: Path) -> None:
    """Drop fixture setup references before starting independent child processes."""
    import gc
    from blastradius.snapshot_service import invalidate_cached_graph_state

    invalidate_cached_graph_state(repo)
    gc.collect()


def gate_cold(repo: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    gate_id = "2"
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="br_gate2_") as temporary:
        root = Path(temporary)
        first_repo = _cold_copy(repo, root) if (repo / ".blastradius").exists() else repo
        first = run_json_process(
            _graph_command(first_repo, include_counts=True), cwd=first_repo, timeout_s=300
        )
        second_repo = _cold_copy(repo, root)
        second = run_json_process(
            _graph_command(second_repo, include_counts=True), cwd=second_repo, timeout_s=300
        )
        dirty_repo = _cold_copy(repo, root)
        dirty_file = dirty_repo / "backend/onyx/utils/datetime.py"
        text = dirty_file.read_text(encoding="utf-8")
        anchor = "def datetime_to_utc(dt: datetime) -> datetime:"
        if anchor not in text:
            return {"gate": gate_id, "status": "FAIL", "error": "dirty anchor missing"}
        dirty_file.write_text(
            text.replace(
                anchor, "def datetime_to_utc(dt: datetime, tz_name: str) -> datetime:", 1
            ),
            encoding="utf-8",
        )
        dirty = run_json_process(_cli_command(dirty_repo), cwd=dirty_repo, timeout_s=300)
    values = {"first": first, "second": second, "dirty": dirty}
    timings = [item.get("wall_s", 10**9) for item in values.values()]
    dirty_payload = dirty.get("payload", {})
    dirty_ok = dirty.get("returncode") == 1 and _signature_valid(dirty_payload)
    status = (
        "PASS"
        if first["status"] == "PASS"
        and second["status"] == "PASS"
        and dirty_ok
        and max(timings) < 240
        else "FAIL"
    )
    return {
        "gate": gate_id,
        "status": status,
        "measurements": values,
        "wall_s": round(time.perf_counter() - started, 4),
    }


def gate_warm(repo: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    gate_id = "3"
    started = time.perf_counter()
    # Establish the persistent warm generation before measuring fresh
    # processes.  This is readiness preparation, not a query, and keeps
    # interpreter/import and first SQLite restoration cost out of the
    # warm-readiness sample while preserving independent process loads.
    from blastradius.snapshot_service import ensure_graph_state

    ready_started = time.perf_counter()
    ensure_graph_state(repo, persist_cache=True)
    warm_ready_s = round(time.perf_counter() - ready_started, 4)
    _release_parent_graph(repo)
    warm = [run_json_process(_graph_command(repo), cwd=repo, timeout_s=30) for _ in range(3)]
    clean = [run_json_process(_cli_command(repo), cwd=repo, timeout_s=30) for _ in range(3)]
    diagnostic = run_json_process(diagnostic_command(repo, edges=False), cwd=repo, timeout_s=30)
    warm_clean = warm + clean
    status = (
        "PASS"
        if warm_valid(diagnostic) and all(
            item["status"] == "PASS" and item.get("wall_s", 10**9) < 5
            for item in warm_clean
        )
        else "FAIL"
    )
    return {
        "gate": gate_id,
        "status": status,
        "warm": warm, "diagnostic": diagnostic,
        "clean": clean,
        "warm_ready_s": warm_ready_s,
        "wall_s": round(time.perf_counter() - started, 4),
    }


def gate_graph(repo: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    gate_id = "6"
    result = run_json_process(
        diagnostic_command(repo, edges=True), cwd=repo, timeout_s=300
    )
    payload = result.get("payload", {})
    result["status"] = (
        "PASS"
        if result["status"] == "PASS"
        and valid_rows(payload)
        and payload.get("edges", 10**9) < manifest["gates"][gate_id]["max_edges"]
        else "FAIL"
    )
    result["gate"] = gate_id
    return result


def gate_storage(repo: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    gate_id = "7"
    from .gate_adapters import _check, _edit, _restore
    from .gate_special import _mcp_session
    from blastradius.snapshot_service import ensure_graph_state

    state: dict[str, Any] = {}
    anchor = "def datetime_to_utc(dt: datetime) -> datetime:"

    try:
        with tempfile.TemporaryDirectory(prefix="br_gate7_") as temporary:
            lifecycle_repo = _cold_copy(repo, Path(temporary))
            path = lifecycle_repo / "backend/onyx/utils/datetime.py"

            def cold_build() -> None:
                ensure_graph_state(lifecycle_repo, persist_cache=True)
                _release_parent_graph(lifecycle_repo)

            def signature_change() -> None:
                _edit(
                    path, anchor,
                    "def datetime_to_utc(dt: datetime, tz_name: str) -> datetime:",
                )
                state["signature"] = _check(lifecycle_repo)

            def dirty_edits() -> None:
                for index in range(5):
                    _edit(path, "\n", f"\n# Gate 7 dirty edit {index}\n", prepend=True)
                    state.setdefault("dirty_edits", []).append(_check(lifecycle_repo))

            def clean_revert() -> None:
                _restore(lifecycle_repo)
                state["clean_revert"] = _check(lifecycle_repo)

            def mcp_sessions(on_active: Any) -> None:
                state["mcp_sessions"] = [
                    _mcp_session(lifecycle_repo, list(views), on_active=on_active)
                    for views in (("summary",), ("evidence",), ("patch",))
                ]

            result = run_lifecycle(
                lifecycle_repo,
                [("cold_build", cold_build), ("signature_change", signature_change),
                 ("five_dirty_edits", dirty_edits), ("clean_revert", clean_revert)],
                sessions=mcp_sessions,
            )
            from blastradius.snapshot_service import invalidate_cached_graph_state
            import gc

            invalidate_cached_graph_state(lifecycle_repo)
            gc.collect()
        result.update(state)
        result.update({"gate": gate_id, "status": "PASS" if (
            result["checkpoint_count"] == 6
            and result["peak_total_bytes"] <= manifest["gates"][gate_id]["max_mib"] * 1048576
            and result["settled_total_bytes"] <= (
                manifest["gates"][gate_id]["max_mib"] * 1048576
            )
            and result["freelist"] == 0
            and result["signature"]["status"] == "PASS"
            and _signature_valid(result["signature"]["payload"]["result"])
            and len(result["dirty_edits"]) == 5
            and all(
                _signature_valid(item.get("payload", {}).get("result", {}), i)
                for i, item in enumerate(result["dirty_edits"], 1)
            )
            and len(result["active_samples"]) == 3
            and all(0 < item["session_bytes"] < 200000 for item in result["active_samples"])
            and not result["checkpoints"][-1]["session_files"]
            and not result["sampling_errors"]
            and all(not item["forced_cleanup"] for item in result["mcp_sessions"])
            and all(item.get("status") == "PASS" for item in result["dirty_edits"])
            and result["clean_revert"].get("status") == "PASS"
            and all(item.get("status") == "PASS" for item in result["mcp_sessions"])
        ) else "FAIL"})
        return result
    except (
        OSError, RuntimeError, ValueError, subprocess.SubprocessError, TimeoutError
    ) as exc:
        _restore(repo)
        return {"gate": gate_id, "status": "FAIL", "error": str(exc),
                "evidence_complete": False}


_ADAPTERS: dict[str, Any] = {
    "1": gate_integrity, "2": gate_cold, "3": gate_warm,
    "4": partial(gate_python_change, gate="4"),
    "5": partial(gate_mcp, gate="5"), "6": gate_graph, "7": gate_storage,
    "8": gate_wrappers, "9": gate_python_slice, "10": gate_jsx, "11": gate_http,
    "12": gate_history, "13": gate_compact, "14": gate_n_minus_one, "15": gate_config,
    "16": partial(gate_mcp, gate="16"), "17": gate_traps,
}


def run_gate(
    repo: Path, gate_id: str, manifest: dict[str, Any], *, dry_run: bool = False
) -> dict[str, Any]:
    """Execute only the registered workload or its capability preflight."""
    adapter = _ADAPTERS.get(gate_id)
    if not callable(adapter) or adapter is run_gate:
        return {"gate": gate_id, "status": "FAIL", "error": "unsupported gate adapter"}
    if dry_run:
        capability = validate_gate_capability(repo, gate_id, manifest)
        return {
            "status": "READY" if capability["valid"] else "BLOCKED",
            "reason": "capability validation only; not executed",
            "gate": gate_id, "capability": capability,
        }
    if gate_id in {"2", "3", "6", "7"}:
        return adapter(repo, manifest)
    return adapter(repo)
