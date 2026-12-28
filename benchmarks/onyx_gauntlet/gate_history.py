"""Replay historical producer changes against one owned parent Git checkout."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .checkpoints import write_json_atomic
from .measurements import run_json_process


SCENARIOS: dict[str, tuple[set[str], set[str]]] = {
    "c39ecb73": (
        {"backend/onyx/server/features/mcp/client.py"},
        {"backend/onyx/tools/tool_implementations/mcp/mcp_tool.py",
         "backend/tests/unit/onyx/server/features/mcp/test_mcp_client.py"},
    ),
    "9da4631e": (
        {"backend/ee/onyx/server/tenants/tenant_delete.py"},
        {"backend/ee/onyx/server/tenants/control_plane_api.py"},
    ),
    "d987e3b4": (
        {"backend/onyx/tools/plugin_hooks.py", "backend/onyx/tools/interface.py"},
        {"backend/onyx/agents/tool_execution.py", "backend/onyx/agents/tools.py"},
    ),
}

_HISTORICAL_OBJECT_REPO = "BLASTRADIUS_HISTORICAL_OBJECT_REPO"
_HISTORICAL_PARENTS = {
    "c39ecb73": "7e41fd3add1f57b5e3656f3cb6ab96d6b2d9de1e",
    "9da4631e": "e356e13d7d2a430780616c7d43c99e10aa3a7eba",
    "d987e3b4": "558c4aa6b2379663570e344b62536903c07a27b1",
}


def _historical_object_repo(repo: Path) -> Path:
    """Select and verify the optional complete historical object store."""
    configured = os.environ.get(_HISTORICAL_OBJECT_REPO)
    if not configured:
        return repo
    source = Path(configured).resolve()
    if source == repo.resolve() or not (source / ".git").exists():
        raise ValueError("configured historical object repository is invalid")
    required = [*SCENARIOS, *_HISTORICAL_PARENTS.values()]
    missing = [
        revision for revision in required
        if _git(source, "cat-file", "-e", f"{revision}^{{commit}}").returncode
    ]
    if missing:
        raise ValueError(
            "historical object repository is missing commits: " + ", ".join(missing)
        )
    for short, parent in _HISTORICAL_PARENTS.items():
        commit = _git(source, "rev-parse", short).stdout.decode("ascii").strip()
        actual = _git(source, "rev-parse", f"{commit}^").stdout.decode("ascii").strip()
        if actual != parent:
            raise ValueError(f"historical parent mismatch for {short}")
    objects = _git(source, "rev-list", "--objects", *required)
    if objects.returncode:
        raise ValueError("could not enumerate historical objects")
    object_ids = b"\n".join(
        line.split(b" ", 1)[0]
        for line in objects.stdout.splitlines()
        if line
    )
    batch = subprocess.run(
        ["git", "-c", f"safe.directory={source}", "-C", str(source),
         "cat-file", "--batch-check=%(objectname) %(objecttype)"],
        input=object_ids, capture_output=True, check=False,
    )
    missing_objects = [
        line for line in batch.stdout.decode("utf-8", errors="replace").splitlines()
        if line.endswith(" missing")
    ]
    if missing_objects:
        raise ValueError(
            f"historical object repository has {len(missing_objects)} missing objects"
        )
    return source


def _confirmed(value: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in value.get("findings", [])
            if isinstance(item, dict) and item.get("status") == "confirmed_break"]


def _finding_identity(item: dict[str, Any]) -> tuple[str, str, int, str, str]:
    """Return stable provenance for comparing uncertainty across replay states."""
    evidence = item.get("evidence")
    return (
        str(item.get("kind", "")),
        str(item.get("file", "")),
        int(item.get("line", 0) or 0),
        str(item.get("reason", "")),
        json.dumps(evidence, sort_keys=True, separators=(",", ":"))
        if isinstance(evidence, dict) else "",
    )


def _uncertainty(value: dict[str, Any]) -> set[tuple[str, str, int, str, str]]:
    findings = value.get("findings", [])
    return {
        _finding_identity(item)
        for item in findings
        if isinstance(item, dict) and item.get("status") == "indeterminate"
    }


def _nonbreaking_provenance(value: dict[str, Any]) -> set[tuple[str, str, int, str, str]]:
    findings = value.get("findings", [])
    return {
        _finding_identity(item)
        for item in findings
        if isinstance(item, dict) and item.get("status") != "confirmed_break"
    }


def _replay_valid(
    baseline: dict[str, Any], producer: dict[str, Any], repaired: dict[str, Any],
    producer_files: set[str], repair_scope: dict[str, dict[str, str | None]] | None = None,
    source_hashes: dict[str, dict[str, str | None]] | None = None,
    producer_breaks: int = 0,
) -> bool:
    """Accept only completed states with genuine semantic repair, not mere hash changes.

    A changed consumer hash alone does not establish that the relevant call was
    correctly repaired.  Requires successful baseline execution, genuine producer
    mutation, preserved consumer bytes in producer-only state, correct producer
    bindings, coordinated repair sources, targeted semantic verification, no
    remaining mandatory confirmed breaks, and at least one genuine historical
    catch across all scenarios.
    """
    # A clean parent has no findings.  A parent with pre-existing uncertainty
    # is also a valid measurement, but only when that uncertainty is carried
    # forward by exact finding provenance; it is not silently discarded.
    baseline_status = baseline.get("overall_status")
    baseline_findings = baseline.get("findings")
    if baseline_status not in {"clean", "not_applicable", "indeterminate"}:
        return False
    if not isinstance(baseline_findings, list):
        return False
    if baseline_status in {"clean", "not_applicable"} and (
        baseline_findings or baseline.get("unknown_scope_count", 0) != 0
    ):
        return False
    if baseline_status == "indeterminate" and (
        not baseline.get("applicable") or not _uncertainty(baseline)
        or _confirmed(baseline)
    ):
        return False

    # Producer and repaired states must have executed (not timed out/failed).
    for state in (producer, repaired):
        if state.get("applicable") is not True or state.get("execution_status") is not None:
            return False
        if not isinstance(state.get("findings"), list):
            return False

    # Indeterminate overall status requires at least one compatible finding
    # (unrelated compatible findings alone are not proof of repair).
    for state in (producer, repaired):
        if state.get("overall_status") == "indeterminate" and not any(
            item.get("status") == "compatible" for item in state["findings"]
        ):
            return False

    # No confirmed breaks may remain in the repaired (coordinated) state.
    if _confirmed(repaired):
        return False

    baseline_uncertainty = _uncertainty(baseline)
    if baseline_uncertainty and (
        not baseline_uncertainty <= _nonbreaking_provenance(producer)
        or not baseline_uncertainty <= _nonbreaking_provenance(repaired)
    ):
        return False

    # Repair scope must reference real parent/child pairs with distinct hashes.
    if repair_scope is not None and (
        not repair_scope or any(
            not item.get("parent") or not item.get("child")
            or item["parent"] == item["child"]
            for item in repair_scope.values()
        )
    ):
        return False

    # Genuine producer mutation: source hashes must differ for producer files.
    if source_hashes is not None:
        for rel in producer_files:
            entry = source_hashes.get(rel, {})
            parent = entry.get("parent")
            child = entry.get("child")
            if parent is None or child is None or parent == child:
                return False

    # The gate-level result requires a genuine catch across the scenario set.
    # Individual safe-control scenarios may legitimately have zero catches.

    # Every producer-only confirmed break must reference a producer file or its evidence.
    for item in _confirmed(producer):
        file_ref = item.get("file")
        evidence_producer = item.get("evidence", {}).get("producer_file")
        if file_ref not in producer_files and evidence_producer not in producer_files:
            return False

    # No unresolved required consumer hidden behind unrelated compatible findings.
    producer_consumer_files = {
        item.get("file") for item in _confirmed(producer) if item.get("file")
    }
    if producer_consumer_files and repaired.get("overall_status") == "indeterminate":
        repaired_compatible_files = {
            item.get("file")
            for item in repaired.get("findings", [])
            if item.get("status") == "compatible" and item.get("file")
        }
        if not producer_consumer_files <= repaired_compatible_files:
            return False

    return True


def _git(repo: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", f"safe.directory={repo}",
         "-c", f"safe.directory={repo / '.git'}", "-c", "core.longpaths=true",
         "-C", str(repo), *args], capture_output=True, check=False, timeout=timeout,
    )


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _persist(path: Path, data: dict[str, Any]) -> None:
    write_json_atomic(path, data)


def _baseline_invariant_preflight(
    repo: Path, expected_parent: str, expected_inventory: set[str]
) -> dict[str, Any]:
    """Reject a dirty or incomplete historical fixture before graph work."""
    head = _git(repo, "rev-parse", "HEAD")
    status = _git(repo, "status", "--porcelain=v1", "--untracked-files=all")
    tracked = _git(repo, "ls-files", "-z")
    actual_head = (
        head.stdout.decode("ascii", errors="replace").strip()
        if head.returncode == 0 else ""
    )
    dirty = (
        status.stdout.decode("utf-8", errors="replace").splitlines()
        if status.returncode == 0 else []
    )
    actual_inventory = (
        set(tracked.stdout.decode("utf-8", errors="replace").split("\0"))
        if tracked.returncode == 0 else set()
    )
    actual_inventory.discard("")
    diagnostics: list[str] = []
    if actual_head != expected_parent:
        diagnostics.append(
            f"expected parent {expected_parent}, found {actual_head or 'unavailable'}"
        )
    if dirty:
        diagnostics.append(f"working tree is dirty ({len(dirty)} entries)")
    missing = sorted(path for path in expected_inventory if path not in actual_inventory)
    unexpected = sorted(path for path in actual_inventory if path not in expected_inventory)
    if missing:
        diagnostics.append(f"missing tracked paths ({len(missing)}): {', '.join(missing[:5])}")
    if unexpected:
        diagnostics.append(
            f"tracked paths are not in expected parent ({len(unexpected)}): "
            f"{', '.join(unexpected[:5])}"
        )
    physical_missing = sorted(path for path in expected_inventory if not (repo / path).is_file())
    if physical_missing:
        diagnostics.append(
            f"missing physical source files ({len(physical_missing)}): "
            f"{', '.join(physical_missing[:5])}"
        )
    folded: dict[str, list[str]] = {}
    for path in expected_inventory:
        folded.setdefault(path.casefold(), []).append(path)
    collisions = sorted(
        ",".join(sorted(paths)) for paths in folded.values() if len(paths) > 1
    )
    if collisions:
        diagnostics.append(f"case-insensitive path collisions: {', '.join(collisions[:5])}")
    symlinks = sorted(
        path for path in expected_inventory
        if (repo / path).is_symlink()
    )
    if symlinks:
        diagnostics.append(f"source symlinks require review: {', '.join(symlinks[:5])}")
    return {
        "status": "PASS" if not diagnostics else "BLOCKED",
        "expected_parent": expected_parent,
        "actual_head": actual_head,
        "tracked_count": len(actual_inventory),
        "expected_inventory_count": len(expected_inventory),
        "unexpected_tracked": unexpected,
        "physical_missing": physical_missing,
        "case_collisions": collisions,
        "source_symlinks": symlinks,
        "dirty_entries": dirty[:10],
        "diagnostics": diagnostics,
    }


def _measure(
    repo: Path, *, baseline: bool, targets: set[str] | None = None
) -> dict[str, Any]:
    target_expr = (
        f", changed_files=set({sorted(targets)!r})" if targets is not None else ""
    )
    if baseline:
        code = (
            "import json,time; from pathlib import Path; "
            "from blastradius.snapshot_service import ensure_graph_state; "
            "from blastradius.repo_contract_checks import run_repo_contract_checks; "
            "p=Path.cwd(); t=time.perf_counter(); ensure_graph_state(p,persist_cache=True); "
            "build=time.perf_counter()-t; t=time.perf_counter(); "
            f"r=run_repo_contract_checks(p,persist_cache=True{target_expr}); "
            "print(json.dumps({'result':r,'build_s':build,'check_s':time.perf_counter()-t}))"
        )
        timeout = 300
    else:
        code = (
            "import json,time; from pathlib import Path; "
            "from blastradius.repo_contract_checks import run_repo_contract_checks; "
            "t=time.perf_counter(); "
            f"r=run_repo_contract_checks(Path.cwd(),persist_cache=True{target_expr}); "
            "print(json.dumps({'result':r,'check_s':time.perf_counter()-t}))"
        )
        timeout = 120
    return run_json_process([sys.executable, "-c", code], cwd=repo, timeout_s=timeout)


def _state(record: dict[str, Any]) -> dict[str, Any]:
    payload = record.get("payload")
    if record.get("status") != "PASS" or not isinstance(payload, dict):
        return {"applicable": False, "overall_status": "indeterminate", "findings": [],
                "execution_status": record.get("status"), "error": record.get("error")}
    result = payload.get("result")
    return result if isinstance(result, dict) else {
        "applicable": False, "overall_status": "indeterminate", "findings": [],
        "error": "missing result"}


def _replay_historical_commit(repo: Path, short_commit: str, root: Path) -> dict[str, Any]:
    """Build one parent fixture and inspect three sequential immutable source states."""
    started = time.perf_counter()
    commit_run = _git(repo, "rev-parse", short_commit)
    if commit_run.returncode:
        return {"commit": short_commit, "status": "BLOCKED", "error": "commit unavailable"}
    commit = commit_run.stdout.decode("ascii").strip()
    parent_run = _git(repo, "rev-parse", f"{commit}^")
    if parent_run.returncode:
        return {"commit": commit, "status": "FAIL", "error": "parent unavailable"}
    parent = parent_run.stdout.decode("ascii").strip()
    producers, consumers = SCENARIOS[short_commit]
    fixture = root / f"parent_{short_commit}"
    clone = subprocess.run(
        ["git", "-c", f"safe.directory={repo}",
         "-c", f"safe.directory={repo / '.git'}", "clone", "--local", "--no-checkout",
         "--no-hardlinks",
         str(repo), str(fixture)], capture_output=True, check=False, timeout=180,
    )
    if clone.returncode:
        return {"commit": commit, "parent": parent, "status": "FAIL",
                "error": clone.stderr.decode("utf-8", errors="replace")[-500:]}
    sparse = _git(fixture, "sparse-checkout", "disable")
    if sparse.returncode:
        return {"commit": commit, "parent": parent, "status": "FAIL",
                "error": "could not disable sparse checkout: "
                + sparse.stderr.decode("utf-8", errors="replace")[-500:]}
    checkout = _git(fixture, "checkout", "--force", "--detach", parent, timeout=180)
    if checkout.returncode:
        return {"commit": commit, "parent": parent, "status": "FAIL",
                "error": checkout.stderr.decode("utf-8", errors="replace")[-500:]}
    reset = _git(fixture, "reset", "--hard", "--quiet", parent, timeout=180)
    if reset.returncode:
        return {"commit": commit, "parent": parent, "status": "FAIL",
                "error": "could not materialize historical parent: "
                + reset.stderr.decode("utf-8", errors="replace")[-500:]}
    evidence = root / f"{short_commit}_states.json"
    report: dict[str, Any] = {
        "commit": commit, "parent": parent, "status": "INCOMPLETE",
        "producer_files": sorted(producers), "consumer_files": sorted(consumers),
        "states": {}, "fixture_s": round(time.perf_counter()-started, 4),
    }
    inventory_run = _git(fixture, "ls-tree", "-r", "--name-only", parent)
    expected_inventory = set(
        inventory_run.stdout.decode("utf-8").splitlines()
        if inventory_run.returncode == 0 else ()
    )
    expected_inventory.discard("")
    report["baseline_preflight"] = _baseline_invariant_preflight(
        fixture, parent, expected_inventory
    )
    _persist(evidence, report)
    if report["baseline_preflight"]["status"] != "PASS":
        report.update(status="BLOCKED", error="baseline invariant preflight failed")
        _persist(evidence, report)
        return report
    changed_run = _git(repo, "diff", "--name-only", parent, commit, "--", "backend")
    if changed_run.returncode:
        raise ValueError("historical changed-file inventory unavailable")
    changed = {
        rel for rel in changed_run.stdout.decode("utf-8").splitlines()
        if rel.endswith((".py", ".ts", ".tsx", ".jsx", ".json"))
    }
    original: dict[str, bytes | None] = {}
    child: dict[str, bytes | None] = {}
    for rel in sorted(changed | producers | consumers):
        target = fixture / rel
        original[rel] = target.read_bytes() if target.is_file() else None
        blob = _git(repo, "show", f"{commit}:{rel}")
        child[rel] = blob.stdout if blob.returncode == 0 else None
    if not all(original[rel] is not None and child[rel] is not None for rel in producers):
        raise ValueError("producer blob missing in historical state")
    if not any(original[rel] != child[rel] for rel in producers):
        raise ValueError("empty producer mutation")
    report["source_hashes"] = {
        rel: {"parent": _digest(original[rel]) if original[rel] is not None else None,
              "child": _digest(child[rel]) if child[rel] is not None else None}
        for rel in sorted(original)
    }
    baseline_measure = _measure(fixture, baseline=True)
    baseline = _state(baseline_measure)
    report["states"]["baseline"] = {"measurement": baseline_measure, "result": baseline}
    report["baseline_uncertainty"] = sorted(
        _finding_identity(item) for item in baseline.get("findings", [])
        if isinstance(item, dict) and item.get("status") == "indeterminate"
    )
    _persist(evidence, report)
    if baseline_measure.get("status") != "PASS" or baseline.get("findings") != []:
        report.update(status="FAIL", error="baseline execution incomplete or dirty")
        _persist(evidence, report)
        return report
    for rel in sorted(producers):
        data = child[rel]
        assert data is not None
        (fixture / rel).write_bytes(data)
    producer_measure = _measure(fixture, baseline=False, targets=producers)
    producer = _state(producer_measure)
    report["states"]["producer_only"] = {"measurement": producer_measure, "result": producer}
    _persist(evidence, report)
    if producer_measure.get("status") != "PASS":
        report.update(status="FAIL", error="producer execution incomplete")
        _persist(evidence, report)
        return report
    for rel in sorted(consumers - producers):
        if (fixture / rel).read_bytes() != original[rel]:
            raise ValueError(f"parent consumer changed in producer-only state: {rel}")
    for rel in sorted(changed - producers):
        target = fixture / rel
        data = child[rel]
        if data is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    repaired_measure = _measure(
        fixture, baseline=False, targets=producers | consumers
    )
    repaired = _state(repaired_measure)
    report["states"]["coordinated_repair"] = {"measurement": repaired_measure,
                                                "result": repaired}
    report["repair_source_verified"] = all(
        ((fixture / rel).read_bytes() if (fixture / rel).is_file() else None) == child[rel]
        for rel in changed
    )
    report["repair_scope"] = {
        rel: report["source_hashes"].get(rel, {})
        for rel in sorted(consumers)
        if rel not in producers
    }
    report["producer_breaks"] = len(_confirmed(producer))
    report["status"] = "PASS" if report["repair_source_verified"] and _replay_valid(
        baseline, producer, repaired, producers, report["repair_scope"],
        report.get("source_hashes"), report.get("producer_breaks", 0),
    ) else "FAIL"
    report["wall_s"] = round(time.perf_counter()-started, 4)
    _persist(evidence, report)
    return report


def gate_history(repo: Path) -> dict[str, Any]:
    """Run the three pinned historical scenarios and persist each state immediately."""
    started = time.perf_counter()
    replays: list[dict[str, Any]] = []
    root = Path(tempfile.mkdtemp(prefix="br_gate12_"))
    try:
        object_repo = _historical_object_repo(repo)
    except (OSError, ValueError) as exc:
        return {"gate": "12", "status": "FAIL", "historical_replays": [],
                "required": list(SCENARIOS), "evidence_dir": str(root),
                "error": str(exc), "wall_s": round(time.perf_counter() - started, 4)}
    for commit in SCENARIOS:
        try:
            replay = _replay_historical_commit(object_repo, commit, root)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            replay = {"commit": commit, "status": "FAIL", "error": str(exc)}
        replays.append(replay)
        _persist(root / "progress.json", {"historical_replays": replays})
    return {"gate": "12", "status": "PASS" if all(r.get("status") == "PASS" for r in replays)
            and any(r.get("producer_breaks", 0) > 0 for r in replays) else "FAIL",
            "historical_replays": replays, "required": list(SCENARIOS), "evidence_dir": str(root),
            "wall_s": round(time.perf_counter()-started, 4)}
