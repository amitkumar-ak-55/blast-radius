"""Fail-closed historical replay acceptance checks."""

from __future__ import annotations

import sys
import subprocess
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks"))

from onyx_gauntlet.gate_history import (
    _baseline_invariant_preflight,
    _replay_valid,
    gate_history,
)
from blastradius.repo_contract_checks import run_repo_contract_checks
from blastradius.snapshot_service import ensure_graph_state


def _state(*findings: dict[str, object], status: str = "clean") -> dict[str, object]:
    return {"applicable": True, "overall_status": status, "findings": list(findings)}


def test_historical_replay_rejects_indeterminate_and_unrelated_breaks() -> None:
    producer = _state({
        "status": "confirmed_break", "file": "consumer.py",
        "evidence": {"producer_file": "producer.py"},
    })
    assert _replay_valid(_state(), producer, _state(), {"producer.py"}, producer_breaks=1)
    assert not _replay_valid(
        _state(), producer, _state(status="indeterminate"), {"producer.py"},
        producer_breaks=1,
    )
    assert not _replay_valid(
        _state(), producer, _state({"status": "confirmed_break"}), {"producer.py"},
        producer_breaks=1,
    )
    assert not _replay_valid(
        _state(), _state({"status": "confirmed_break", "file": "other.py"}),
        _state(), {"producer.py"}, producer_breaks=1,
    )
    assert not _replay_valid(
        _state(), producer, {"applicable": True, "overall_status": "clean"},
        {"producer.py"}, producer_breaks=1,
    )


def test_completed_repair_with_unrelated_static_uncertainty() -> None:
    producer = _state({
        "status": "confirmed_break", "file": "consumer.py",
        "evidence": {"producer_file": "producer.py"},
    })
    repaired = _state(
        {"status": "compatible", "file": "consumer.py"},
        {"status": "indeterminate", "file": "unrelated.py"},
        status="indeterminate",
    )
    assert _replay_valid(_state(), producer, repaired, {"producer.py"}, producer_breaks=1)
    assert not _replay_valid(
        _state(), producer,
        {**repaired, "execution_status": "TIMEOUT"}, {"producer.py"},
        producer_breaks=1,
    )


def test_historical_producer_local_calls_are_in_scope() -> None:
    producer = _state({
        "status": "confirmed_break", "file": "producer.py",
        "evidence": {"producer_file": "dependency.py"},
    })
    repaired = _state({"status": "compatible", "file": "producer.py"})
    assert _replay_valid(_state(), producer, repaired, {"producer.py"}, producer_breaks=1)
    unrelated = _state({
        "status": "confirmed_break", "file": "unrelated.py",
        "evidence": {"producer_file": "dependency.py"},
    })
    assert not _replay_valid(_state(), unrelated, repaired, {"producer.py"}, producer_breaks=1)


def test_historical_gate_requires_at_least_one_catch(monkeypatch: object, tmp_path: Path) -> None:
    from onyx_gauntlet import gate_history as module

    def no_catch(repo: Path, commit: str, root: Path) -> dict[str, object]:
        return {"commit": commit, "status": "PASS", "producer_breaks": 0}

    module._replay_historical_commit = no_catch
    result = gate_history(tmp_path)
    assert result["status"] == "FAIL"


def test_rejects_empty_producer_mutation() -> None:
    """Same source hash for producer file means no genuine mutation."""
    producer = _state({
        "status": "confirmed_break", "file": "consumer.py",
        "evidence": {"producer_file": "producer.py"},
    })
    source_hashes = {"producer.py": {"parent": "abc", "child": "abc"}}
    assert not _replay_valid(
        _state(), producer, _state(), {"producer.py"},
        source_hashes=source_hashes, producer_breaks=3,
    )


def test_rejects_producer_consumer_inversion() -> None:
    """Producer-only confirmed break must reference a producer file."""
    producer = _state({
        "status": "confirmed_break", "file": "unrelated.py",
        "evidence": {"producer_file": "dependency.py"},
    })
    assert not _replay_valid(
        _state(), producer, _state(), {"producer.py"},
        producer_breaks=1,
    )


def test_rejects_changed_hash_without_semantic_repair() -> None:
    """Confirmed breaks remaining in repaired state mean no semantic repair."""
    producer = _state({
        "status": "confirmed_break", "file": "consumer.py",
        "evidence": {"producer_file": "producer.py"},
    })
    repaired = _state({"status": "confirmed_break", "file": "consumer.py"})
    assert not _replay_valid(
        _state(), producer, repaired, {"producer.py"},
        producer_breaks=1,
    )


def test_rejects_indeterminate_required_consumer() -> None:
    """Indeterminate overall status with no compatible finding is not proof."""
    producer = _state({
        "status": "confirmed_break", "file": "consumer.py",
        "evidence": {"producer_file": "producer.py"},
    })
    repaired = _state(status="indeterminate")
    assert not _replay_valid(
        _state(), producer, repaired, {"producer.py"},
        producer_breaks=1,
    )


def test_rejects_unrelated_compatible_finding_only() -> None:
    """Only unrelated compatible findings do not establish repair."""
    producer = _state({
        "status": "confirmed_break", "file": "consumer.py",
        "evidence": {"producer_file": "producer.py"},
    })
    repaired = _state(
        {"status": "compatible", "file": "unrelated.py"},
        status="indeterminate",
    )
    assert not _replay_valid(
        _state(), producer, repaired, {"producer.py"},
        producer_breaks=1,
    )


def test_rejects_failed_baseline() -> None:
    """Baseline with findings is not a valid starting point."""
    producer = _state({
        "status": "confirmed_break", "file": "consumer.py",
        "evidence": {"producer_file": "producer.py"},
    })
    baseline = _state({"status": "confirmed_break", "file": "x.py"})
    assert not _replay_valid(
        baseline, producer, _state(), {"producer.py"},
        producer_breaks=1,
    )


def test_rejects_missing_producer_evidence() -> None:
    """Producer-only break without producer file or producer_file evidence."""
    producer = _state({
        "status": "confirmed_break", "file": "orphan.py",
    })
    assert not _replay_valid(
        _state(), producer, _state(), {"producer.py"},
        producer_breaks=1,
    )


def test_preflight_rejects_missing_physical_parent_file(tmp_path: Path) -> None:
    """A Git-clean-looking fixture is invalid when its parent source is absent."""
    parent = "parent-commit"
    source = tmp_path / "producer.py"
    source.write_text("value = 1\n", encoding="utf-8")
    result = _baseline_invariant_preflight(tmp_path, parent, {"producer.py"})
    assert result["status"] == "BLOCKED"
    assert result["physical_missing"] == []

    source.unlink()
    result = _baseline_invariant_preflight(tmp_path, parent, {"producer.py"})
    assert result["status"] == "BLOCKED"
    assert result["physical_missing"] == ["producer.py"]


def test_unchanged_git_parent_skips_contract_discovery(tmp_path: Path) -> None:
    """Clean HEADs are not applicable; HTTP uncertainty needs a changed target."""
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend/api.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n"
        "@app.get('/items/{item_id}')\ndef item(item_id: str): return {}\n",
        encoding="utf-8",
    )
    (tmp_path / "consumer.py").write_text(
        "import requests\nrequests.get(f'http://api/items/{value}')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "test@example.invalid"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.name", "test"], check=True
    )
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-q", "-m", "parent"], check=True
    )
    ensure_graph_state(tmp_path, persist_cache=True)
    result = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert result["overall_status"] == "not_applicable"
    assert result["findings"] == []
    assert result["unknown_scope_count"] == 0


def test_preexisting_uncertainty_must_have_exact_state_provenance() -> None:
    uncertainty = {
        "status": "indeterminate", "kind": "http_contract", "file": "consumer.py",
        "line": 4, "reason": "dynamic_url", "evidence": {"receiver": "load"},
    }
    producer = _state(
        uncertainty,
        {"status": "compatible", "file": "consumer.py"},
        {"status": "confirmed_break", "file": "consumer.py",
         "evidence": {"producer_file": "producer.py"}},
        status="indeterminate",
    )
    repaired = _state(
        {**uncertainty, "status": "compatible"}, status="indeterminate"
    )
    baseline = _state(uncertainty, status="indeterminate")
    assert _replay_valid(baseline, producer, repaired, {"producer.py"}, producer_breaks=1)

    changed_uncertainty = {**uncertainty, "line": 9}
    assert not _replay_valid(
        baseline,
        producer,
        _state(changed_uncertainty, status="indeterminate"),
        {"producer.py"},
        producer_breaks=1,
    )


def test_history_measurement_scopes_repair_to_required_targets(
    monkeypatch: object, tmp_path: Path
) -> None:
    from onyx_gauntlet import gate_history as module

    observed: list[list[str]] = []

    def fake_process(command: list[str], **_: object) -> dict[str, object]:
        observed.append(command)
        return {"status": "PASS", "payload": {"result": {}}}

    monkeypatch.setattr(module, "run_json_process", fake_process)
    module._measure(tmp_path, baseline=False, targets={"producer.py", "consumer.py"})
    assert observed
    command = " ".join(observed[0])
    assert "changed_files=set(['consumer.py', 'producer.py'])" in command
