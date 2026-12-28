"""Command-line independent orchestration for the pinned Onyx gauntlet."""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from .gate_validation import (
    _semantic_parity,
    _valid_config_scenario,
    _valid_gate8_inventory,
    valid_gate_evidence,
)

from .checkpoints import markdown_report, read_json, write_json_atomic
from .gates import run_gate, validate_gate_capability
from .workspace import TARGET_COMMIT, establish_workspace, validate_source


@dataclass(frozen=True)
class GauntletConfig:
    workspace: Path
    output_dir: Path
    onyx_source: Path
    selected_gates: tuple[str, ...]
    resume: bool = False
    rerun_failed: bool = False
    dry_run: bool = False


_IGNORED_PARTS = {
    ".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", "dist", "build",
}


def _file_records(root: Path, paths: tuple[Path, ...]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for base in paths:
        if not base.exists():
            continue
        candidates = [base] if base.is_file() else list(base.rglob("*"))
        for path in candidates:
            if not path.is_file() or any(part in _IGNORED_PARTS for part in path.parts):
                continue
            if path.suffix in {".pyc", ".pyo"} or "results" in path.parts:
                continue
            if path == root / "benchmarks" / "onyx_gauntlet" / "manifest.json":
                continue
            data = path.read_bytes()
            records.append({
                "path": path.relative_to(root).as_posix(),
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
    return sorted(records, key=lambda item: item["path"])


def _digest_records(records: list[dict[str, Any]]) -> str:
    encoded = json.dumps(records, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _fingerprint_components(config: GauntletConfig, manifest: dict[str, Any]) -> dict[str, Any]:
    root = Path(__file__).parents[2].resolve()
    production = _file_records(root, (root / "src" / "blastradius", root / "pyproject.toml"))
    harness = _file_records(
        root,
        (
            root / "benchmarks" / "run_onyx_gauntlet.py",
            root / "benchmarks" / "onyx_gauntlet",
            root / "SKILL.md",
            root / "references",
        ),
    )
    manifest_path = Path(__file__).with_name("manifest.json")
    manifest_bytes = manifest_path.read_bytes()
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    return {
        "production": _digest_records(production),
        "harness": _digest_records(harness),
        "manifest": manifest_digest,
        "runtime": {
            "python": platform.python_version(),
            "platform": platform.system(),
            "implementation": platform.python_implementation(),
            "target_commit": manifest["target_commit"],
        },
        "production_files": production,
        "harness_files": harness,
    }


def _fingerprint(config: GauntletConfig, manifest: dict[str, Any]) -> str:
    components = _fingerprint_components(config, manifest)
    canonical = {key: components[key] for key in ("production", "harness", "manifest", "runtime")}
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _load_manifest() -> dict[str, Any]:
    path = Path(__file__).with_name("manifest.json")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("target_commit") != TARGET_COMMIT:
        raise ValueError("invalid Onyx gauntlet manifest")
    if sorted(value.get("gates", {}), key=int) != [str(i) for i in range(1, 18)]:
        raise ValueError("manifest must define exactly gates 1 through 17")
    for gate_id, gate in value["gates"].items():
        if not isinstance(gate, dict) or not isinstance(gate.get("depends_on"), list):
            raise ValueError(f"manifest entry {gate_id} is incomplete")
        for dependency in gate["depends_on"]:
            if dependency not in value["gates"]:
                raise ValueError(f"gate {gate_id} references unknown dependency {dependency}")
    _assert_no_dependency_cycle(value["gates"])
    return value


def _assert_no_dependency_cycle(gates: dict[str, Any]) -> None:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(gate_id: str) -> None:
        if gate_id in visiting:
            raise ValueError(f"dependency cycle includes gate {gate_id}")
        if gate_id in visited:
            return
        visiting.add(gate_id)
        for dependency in gates[gate_id].get("depends_on", []):
            visit(dependency)
        visiting.remove(gate_id)
        visited.add(gate_id)

    for gate_id in gates:
        visit(gate_id)


def _selected(config: GauntletConfig, prior: dict[str, Any] | None) -> tuple[str, ...]:
    selected = list(config.selected_gates)
    if config.rerun_failed and prior:
        selected = [
            gate
            for gate, value in prior.get("gates", {}).items()
            if value.get("status") in {"FAIL", "TIMEOUT", "BLOCKED"}
        ]
    return tuple(sorted(set(selected), key=int))


def _validate_gate_record(gate_id: str, record: dict[str, Any]) -> dict[str, Any]:
    allowed = {"PASS", "FAIL", "TIMEOUT", "BLOCKED", "NOT_MEASURED"}
    status = record.get("status")
    if status not in allowed:
        return {"valid": False, "error": f"gate {gate_id} has invalid status"}
    if status == "PASS":
        if record.get("gate", gate_id) != gate_id:
            return {"valid": False, "error": f"gate {gate_id} identity mismatch"}
        for key, value in record.items():
            if isinstance(value, float) and not math.isfinite(value):
                return {"valid": False, "error": f"gate {gate_id} has invalid {key}"}
            if (key.endswith("_s") or key.endswith("_bytes")) and isinstance(value, (int, float)):
                if isinstance(value, bool) or value < 0:
                    return {"valid": False, "error": f"gate {gate_id} has invalid {key}"}
        try:
            valid = valid_gate_evidence(gate_id, record)
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            valid = False
        if not valid:
            return {"valid": False, "error": f"gate {gate_id} lacks valid gate-specific evidence"}
        if record.get("timeout") is True or record.get("returncode") not in {None, 0}:
            return {"valid": False, "error": f"gate {gate_id} has invalid process evidence"}
        if record.get("evidence_complete") is False:
            return {"valid": False, "error": f"gate {gate_id} has incomplete evidence"}
        required = {
            "7": lambda value: value.get("checkpoint_count") == 6
            and value.get("continuous_monitor") is True,
            "8": lambda value: (
                isinstance(value.get("wrapper_total"), int)
                and value["wrapper_total"] == 412
                and _valid_gate8_inventory(value)
                and isinstance(value.get("resolved"), int)
                and 0 <= value["resolved"] <= value["wrapper_total"]
                and isinstance(value.get("traced_total"), int)
                and value["traced_total"] >= value.get("resolved_traced", 0)
                and value.get("resolved_traced", 0) >= value["resolved"]
            ),
            "9": lambda value: value.get("changed_files") == ["backend/onyx/utils/datetime.py"]
            and value.get("producer_local") in (
                [("backend/onyx/utils/datetime.py", 26)], [["backend/onyx/utils/datetime.py", 26]]
            ),
            "12": lambda value: len(value.get("historical_replays", [])) == 3
            and all(item.get("status") == "PASS" for item in value["historical_replays"])
            and any(item.get("producer_breaks", 0) > 0 for item in value["historical_replays"]),
            "13": lambda value: (
                value.get("same_totals") is True
                and value.get("reduction", 0) >= 15
                and isinstance(value.get("comparisons"), dict)
                and set(value["comparisons"]) == {"3500", "20000"}
                and value["comparisons"]["20000"].get("same_totals") is True
                and value["comparisons"]["20000"].get("reduction", 0) >= 15
                and value["comparisons"]["3500"].get("same_totals") is True
            ),
            "14": lambda value: (
                isinstance(value.get("exact_residual"), dict)
                and value["exact_residual"].get("file", "").endswith(
                    "backend/onyx/server/manage/sso/api.py"
                )
                and value["exact_residual"].get("line") == 121
                and value["exact_residual"].get("status") == "confirmed_break"
                and value["exact_residual"].get("producer", "").endswith(
                    "backend/onyx/server/playground.py"
                )
                and value["exact_residual"].get("symbol") == "restrict_in_playground"
                and value["exact_residual"].get("producer", "").endswith(
                    "backend/onyx/server/playground.py"
                )
                and value["exact_residual"].get("symbol") == "restrict_in_playground"
                and "required argument" in value["exact_residual"].get("reason", "")
                and value.get("other_breaks") == []
                and _semantic_parity(value)
                and value.get("zero_residual_confirmed") is True
                and isinstance(value.get("final_repair_payload"), dict)
                and value.get("final_scope_ok") is True
                and value["final_repair_payload"].get("overall_status")
                in {"compatible", "indeterminate"}
                and not any(
                    item.get("status") == "confirmed_break"
                    for item in value["final_repair_payload"].get("findings", [])
                    if isinstance(item, dict)
                )
                and value.get("repair_evidence", {}).get("restoration_ok") is True
            ),
            "15": lambda value: (
                isinstance(value.get("scenarios"), dict)
                and set(value["scenarios"]) == {"typescript_alias", "nextjs_proxy", "dockerfile"}
                and all(
                    isinstance(s, dict) and _valid_config_scenario(s)
                    for s in value["scenarios"].values()
                )
                and value.get("fixture_preflight", {}).get("status") == "PASS"
                and value.get("global_invalidation_s", 10**9) <= 120
                and value.get("clean_revert_s", 10**9) < 5
            ),
        }
        predicate = required.get(gate_id)
        if predicate is not None and not predicate(record):
            return {"valid": False, "error": f"gate {gate_id} is missing mandatory evidence"}
    return {"valid": True}


def _with_dependencies(selected: tuple[str, ...], manifest: dict[str, Any]) -> tuple[str, ...]:
    if set(selected) != {str(index) for index in range(1, 18)}:
        return selected
    required = set(selected)
    pending = list(selected)
    while pending:
        gate = pending.pop()
        if gate == "14":
            continue
        for dependency in manifest["gates"][gate].get("depends_on", []):
            if dependency not in manifest["gates"]:
                raise ValueError(f"gate {gate} references unknown dependency {dependency}")
            if dependency not in required:
                required.add(dependency)
                pending.append(dependency)
    return tuple(sorted(required, key=int))


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) can terminate a process on Windows.
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 5  # access denied
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run_gauntlet(config: GauntletConfig) -> dict[str, Any]:
    manifest = _load_manifest()
    config.output_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = config.output_dir / "checkpoint.json"
    report_path = config.output_dir / "report.md"
    prior = read_json(checkpoint_path) if config.resume or config.rerun_failed else None
    interrupted: dict[str, Any] | None = None
    alive = False
    if prior and prior.get("status") == "RUNNING":
        previous_pid = prior.get("process", {}).get("pid")
        alive = isinstance(previous_pid, int) and _pid_alive(previous_pid)
        interrupted = {
            "previous_process": prior.get("process"),
            "detected": not alive,
            "resume_operation": "resume compatible completed gates and rerun incomplete gates",
        }
    fingerprint = _fingerprint(config, manifest)
    components = _fingerprint_components(config, manifest)
    if prior and prior.get("fingerprint") != fingerprint:
        raise ValueError("incompatible checkpoint fingerprint")
    source = validate_source(config.onyx_source, manifest["target_commit"])
    compatible_gates: dict[str, Any] = {}
    if prior:
        for gate_id, record in prior.get("gates", {}).items():
            if not isinstance(record, dict):
                continue
            validation = _validate_gate_record(gate_id, record)
            compatible_gates[gate_id] = record if validation["valid"] else {
                "gate": gate_id, "status": "FAIL", "error": validation["error"],
            }
    result: dict[str, Any] = {
        "fingerprint": fingerprint,
        "fingerprints": {
            "production": components["production"],
            "harness": components["harness"],
            "manifest": components["manifest"],
            "combined": fingerprint,
        },
        "manifest": manifest["manifest_version"],
        "source": source,
        "gates": compatible_gates,
        "status": "RUNNING",
        "phase": "capability_validation",
        "process": {"pid": os.getpid(), "executable": sys.executable},
        "heartbeat": time.time(),
        "completed_subchecks": [],
    }
    if interrupted is not None:
        result["interrupted"] = interrupted
    if not config.dry_run:
        write_json_atomic(checkpoint_path, result)
    if source["status"] != "PASS" and not config.dry_run:
        result["status"] = "BLOCKED"
        write_json_atomic(checkpoint_path, result)
        report_path.write_text(markdown_report(result), encoding="utf-8")
        return result
    requested = _selected(config, prior)
    if not requested:
        result["status"] = "INCOMPLETE"
        result["requested_status"] = "INCOMPLETE"
        result["certification_status"] = "INCOMPLETE"
        result["error"] = "no gates selected"
        return result
    selected = _with_dependencies(requested, manifest)
    capabilities = {
        gate: validate_gate_capability(config.onyx_source, gate, manifest, config.workspace)
        for gate in selected
    }
    result["capabilities"] = capabilities
    invalid = [gate for gate, value in capabilities.items() if not value["valid"]]
    if invalid and config.dry_run:
        result["status"] = "INCOMPLETE"
        result["requested_status"] = "INCOMPLETE"
        result["certification_status"] = "INCOMPLETE"
        result["error"] = "capability validation failed"
        return result
    if invalid and not config.dry_run:
        for gate in invalid:
            result["gates"][gate] = {
                "gate": gate,
                "status": "BLOCKED",
                "errors": capabilities[gate]["errors"],
            }
    working_repo = config.onyx_source
    if not config.dry_run:
        from .mutation_log import bind

        recovering = bool(prior and (config.output_dir / "workspace-key.json").is_file())
        if recovering:
            if alive:
                raise RuntimeError("A previous runner is still active")
            bind(config.workspace, config.output_dir, fingerprint, True)
        working_repo = establish_workspace(
            config.onyx_source,
            config.workspace,
            preserve_cache=config.resume or "2" not in selected,
        )
        if not recovering:
            bind(working_repo, config.output_dir, fingerprint, False)
        result["workspace"] = str(working_repo)
    for gate_id in selected:
        if gate_id in invalid:
            continue
        if config.resume and result["gates"].get(gate_id, {}).get("status") == "PASS":
            continue
        try:
            result["phase"] = f"gate_{gate_id}"
            result["heartbeat"] = time.time()
            if not config.dry_run:
                write_json_atomic(checkpoint_path, result)
            record = run_gate(
                working_repo, gate_id, manifest, dry_run=config.dry_run
            )
            if config.dry_run:
                result["gates"][gate_id] = record
            else:
                validation = _validate_gate_record(gate_id, record)
                result["gates"][gate_id] = record if validation["valid"] else {
                    "gate": gate_id,
                    "status": "FAIL",
                    "error": validation["error"], "rejected": record,
                }
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            result["gates"][gate_id] = {"gate": gate_id, "status": "FAIL", "error": str(exc)}
            result.setdefault("failure_details", []).append(
                {"phase": f"gate_{gate_id}", "error": str(exc)}
            )
        if not config.dry_run:
            result["completed_subchecks"].append(f"gate_{gate_id}")
            result["heartbeat"] = time.time()
            write_json_atomic(checkpoint_path, result)
    statuses = [result["gates"].get(gate, {}).get("status") for gate in selected]
    result["requested_status"] = (
        "PASS" if selected and all(status == "PASS" for status in statuses) else "INCOMPLETE"
    )
    all_statuses = [result["gates"].get(str(i), {}).get("status") for i in range(1, 18)]
    result["certification_status"] = (
        "PASS" if all(status == "PASS" for status in all_statuses) else "INCOMPLETE"
    )
    result["completed_gate_count"] = sum(
        status in {"PASS", "FAIL", "TIMEOUT", "BLOCKED"} for status in all_statuses
    )
    result["passed_gate_count"] = sum(status == "PASS" for status in all_statuses)
    result["failed_gate_count"] = sum(
        status in {"FAIL", "TIMEOUT", "BLOCKED"} for status in all_statuses
    )
    result["unmeasured_gate_count"] = sum(
        status not in {"PASS", "FAIL", "TIMEOUT", "BLOCKED"} for status in all_statuses
    )
    result["status"] = (
        result["certification_status"]
        if set(selected) == {str(i) for i in range(1, 18)}
        else result["requested_status"]
    )
    result["phase"] = "complete"
    result["heartbeat"] = time.time()
    if not config.dry_run:
        write_json_atomic(checkpoint_path, result)
        report_path.write_text(markdown_report(result), encoding="utf-8")
    return result
