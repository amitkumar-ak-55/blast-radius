from __future__ import annotations

from pathlib import Path
import json
import shutil
import subprocess
import tempfile

import pytest

from benchmarks.onyx_gauntlet.checkpoints import read_json, write_json_atomic
from benchmarks.onyx_gauntlet.runner import GauntletConfig, _load_manifest, run_gauntlet
from benchmarks.onyx_gauntlet.gates import run_gate
from benchmarks.onyx_gauntlet.measurements import run_json_process
from benchmarks.onyx_gauntlet.storage_lifecycle import StorageMonitor
from benchmarks.onyx_gauntlet.runner import _validate_gate_record
from benchmarks.onyx_gauntlet.runner import _file_records
from benchmarks.onyx_gauntlet.workspace import prepare_workspace
from benchmarks.onyx_gauntlet.gate_adapters import _check, _restore, _write_modified
from benchmarks.onyx_gauntlet.gate_adapters import _collect_relationships
from benchmarks.onyx_gauntlet.gate_adapters import gate_compact
from benchmarks.onyx_gauntlet.gate_validation import (
    gate8_inventory_provenance,
    verify_gate8_source_records,
    valid_gate_evidence,
)
from benchmarks.onyx_gauntlet.gate_special import (
    Gate15FixtureDescriptor,
    _checked,
    _descriptor_is_fresh,
    _expected_relationship_present,
    _restoration_accepted,
    _relationship_transition,
    gate15_fixture_preflight,
    _production_dockerfile,
    gate_config,
    gate_n_minus_one,
)
from blastradius.snapshot_service import ensure_graph_state, invalidate_cached_graph_state


@pytest.mark.parametrize("wall_s, accepted", [(4.999, True), (5.0, False), (5.001, False)])
def test_gate15_restoration_requires_external_wall_under_five_seconds(
    wall_s: float, accepted: bool
) -> None:
    assert _restoration_accepted({"status": "PASS", "wall_s": wall_s}) is accepted


def _relationship_descriptor() -> Gate15FixtureDescriptor:
    return Gate15FixtureDescriptor(
        scenario="typescript_alias",
        mutation_file="web/tsconfig.json",
        original_sha256="",
        original_relationship="edge:web/src/use.ts->web/lib/svc.ts",
        alternative_relationship="edge:web/src/use.ts->web/src/lib/svc.ts",
        affected_consumer="web/src/use.ts",
        relationship_tokens=(
            "web/src/use.ts", "web/lib/svc.ts", "web/src/lib/svc.ts",
        ),
        supporting_evidence=(),
        mutation_anchor="",
        original_bytes=b"{}",
        mutation={},
    )


def test_gate15_descriptor_uses_relative_tokens_across_workspace_roots() -> None:
    descriptor = _relationship_descriptor()
    state = {"relationships": [
        "edge:web/src/use.ts->web/lib/svc.ts:direct",
    ]}
    assert _expected_relationship_present(
        state, descriptor, descriptor.original_relationship
    )
    assert all(not token.startswith("C:/") for token in descriptor.relationship_tokens)


@pytest.mark.parametrize("relationships", [None, [], ["edge:other->file:direct"]])
def test_gate15_descriptor_rejects_missing_or_incorrect_relationships(
    relationships: object,
) -> None:
    descriptor = _relationship_descriptor()
    assert not _expected_relationship_present(
        {"relationships": relationships}, descriptor, descriptor.original_relationship
    )


def test_gate15_descriptor_rejects_incorrect_mutation_hash(tmp_path: Path) -> None:
    descriptor = _relationship_descriptor()
    path = tmp_path / descriptor.mutation_file
    path.parent.mkdir(parents=True)
    path.write_bytes(b"changed")
    assert not _descriptor_is_fresh(tmp_path, descriptor)


def _git_fixture(repo: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.invalid"],
        check=True,
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "fixture"], check=True)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_gate15_cold_relationships_index_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from benchmarks.onyx_gauntlet import gate_adapters

    _write(tmp_path / "svc.py", "def f(): return 1\n")
    _write(tmp_path / "use.py", "from svc import f\nf()\n")
    _git_fixture(tmp_path)
    _write(tmp_path / "svc.py", "def f(): return 2\n")

    def counted(command: list[str], **kwargs):
        command[2] = (
            "from unittest.mock import patch; import blastradius.indexer as ix; "
            "calls=patch.object(ix,'index_repo',wraps=ix.index_repo).start(); "
            + command[2] + "; assert calls.call_count==1, calls.call_count"
        )
        return run_json_process(command, **kwargs)

    monkeypatch.setattr(gate_adapters, "run_json_process", counted)
    record = _check(tmp_path, persist=False, include_relationships=True,
                    relationship_tokens=("svc.py", "use.py"))
    assert record["status"] == "PASS", record
    assert any("use.py->svc.py" in rel for rel in record["payload"]["relationships"])
    assert not (tmp_path / ".blastradius").exists()


def test_gate13_accepts_recovery_envelope_with_profile_specific_shapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import benchmarks.onyx_gauntlet.gate_adapters as adapters

    def payload(*, compact: bool, budget: int) -> dict[str, object]:
        if budget == 3500 and not compact:
            return {
                "target": "backend/onyx/utils/datetime.py",
                "total_affected": 41_851,
                "truncated": True,
                "recovery_hint": "get_blast_radius",
                "risk_score": 10,
                "risk_level": "medium",
                "risk_heuristic": True,
                "omitted_direct_sites": 41_851,
            }
        if compact:
            return {
                "target": "backend/onyx/utils/datetime.py",
                "total_affected": 41_851,
                "truncated": True,
                "recovery_hint": "get_blast_radius",
                "sites_by_file": {"backend/onyx/server.py": [{"line": 1}]},
                "risk_heuristic": True,
                "omitted_direct_sites": 0,
            }
        return {
            "target": "backend/onyx/utils/datetime.py",
            "total_affected": 41_851,
            "truncated": True,
            "affected": [
                {"file": f"backend/onyx/server_{index}.py", "line": index}
                for index in range(100)
            ],
                "risk_score": 10,
                "risk_level": "medium",
                "risk_heuristic": True,
                "omitted_direct_sites": 0,
        }

    def fake_process(*_args: object, **_kwargs: object) -> dict[str, object]:
        pairs = {
            str(budget): {
                "full": payload(compact=False, budget=budget),
                "compact": payload(compact=True, budget=budget),
            }
            for budget in (3500, 20_000)
        }
        return {"status": "PASS", "payload": pairs}

    monkeypatch.setattr(adapters, "run_json_process", fake_process)
    result = gate_compact(tmp_path)
    assert result["status"] == "PASS", result
    assert result["valid_3500"] is True
    assert result["valid_20000"] is True
    assert result["validation_predicates"]["3500"]["full_schema"] is True


def test_manifest_defines_pinned_seventeen_gates() -> None:
    manifest = _load_manifest()
    assert manifest["target_commit"] == "a1c75742d4ce848e56b1dd95e174aff2ba31cd1e"
    assert sorted(manifest["gates"], key=int) == [str(i) for i in range(1, 18)]


def test_atomic_checkpoint_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "checkpoint.json"
    write_json_atomic(path, {"status": "PASS", "gates": {"1": {"status": "PASS"}}})
    assert read_json(path) == {"status": "PASS", "gates": {"1": {"status": "PASS"}}}
    assert not list(tmp_path.glob(".*.tmp"))


def test_resume_keeps_compatible_evidence_across_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import benchmarks.onyx_gauntlet.runner as runner

    monkeypatch.setattr(runner, "validate_source", lambda source, expected: {"status": "PASS"})
    monkeypatch.setattr(
        runner, "validate_gate_capability", lambda repo, gate, manifest, workspace=None: {
            "valid": True, "gate": gate, "errors": []
        }
    )
    config = GauntletConfig(
        tmp_path / "workspace", tmp_path / "out", tmp_path, ("1",), dry_run=True
    )
    first = run_gauntlet(config)
    assert first["status"] == "INCOMPLETE"
    changed = GauntletConfig(
        tmp_path / "workspace", tmp_path / "out", tmp_path, ("2",), resume=True, dry_run=True
    )
    resumed = run_gauntlet(changed)
    assert resumed["capabilities"]["2"]["valid"] is True
    assert not (tmp_path / "out" / "checkpoint.json").exists()


def test_failed_gate_does_not_stop_later_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import benchmarks.onyx_gauntlet.runner as runner

    monkeypatch.setattr(runner, "validate_source", lambda source, expected: {"status": "PASS"})
    monkeypatch.setattr(
        runner, "validate_gate_capability", lambda repo, gate, manifest, workspace=None: {
            "valid": True, "gate": gate, "errors": []
        }
    )
    calls: list[str] = []

    def fake_gate(repo: Path, gate: str, manifest: dict, *, dry_run: bool = False) -> dict:
        calls.append(gate)
        return {"gate": gate, "status": "FAIL" if gate == "1" else "PASS", "evidence": True}

    monkeypatch.setattr(runner, "run_gate", fake_gate)
    config = GauntletConfig(tmp_path / "workspace", tmp_path / "out", tmp_path, ("1", "2"))
    result = run_gauntlet(config)
    assert calls == ["1", "2"]
    assert result["status"] == "INCOMPLETE"


def test_malformed_checkpoint_is_not_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import benchmarks.onyx_gauntlet.runner as runner

    out = tmp_path / "out"
    out.mkdir()
    (out / "checkpoint.json").write_text("not json", encoding="utf-8")
    monkeypatch.setattr(runner, "validate_source", lambda source, expected: {"status": "PASS"})
    monkeypatch.setattr(
        runner, "run_gate", lambda repo, gate, manifest, dry_run=False: {"status": "PASS"}
    )
    with pytest.raises(ValueError, match="malformed checkpoint"):
        run_gauntlet(GauntletConfig(tmp_path / "workspace", out, tmp_path, ("1",), resume=True))


def test_non_dry_run_uses_owned_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import benchmarks.onyx_gauntlet.runner as runner

    monkeypatch.setattr(runner, "validate_source", lambda source, expected: {"status": "PASS"})
    monkeypatch.setattr(
        runner, "validate_gate_capability", lambda repo, gate, manifest, workspace=None: {
            "valid": True, "gate": gate, "errors": []
        }
    )
    destination = tmp_path / "owned"
    monkeypatch.setattr(
        runner, "establish_workspace", lambda source, target, preserve_cache=False: destination
    )
    observed: list[Path] = []

    def fake_gate(repo: Path, gate: str, manifest: dict, *, dry_run: bool = False) -> dict:
        observed.append(repo)
        return {"status": "PASS", "evidence": True}

    monkeypatch.setattr(runner, "run_gate", fake_gate)
    result = run_gauntlet(GauntletConfig(destination, tmp_path / "out", tmp_path, ("1",)))
    assert result["status"] == "INCOMPLETE"
    assert observed == [destination]


def test_all_gate_adapters_are_ready_without_running_onyx() -> None:
    manifest = _load_manifest()
    for gate in (str(i) for i in range(1, 18)):
        result = run_gate(Path("."), gate, manifest, dry_run=True)
        assert result["status"] == "BLOCKED", gate


def test_selective_pass_is_not_full_certification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import benchmarks.onyx_gauntlet.runner as runner

    monkeypatch.setattr(runner, "validate_source", lambda source, expected: {"status": "PASS"})
    monkeypatch.setattr(
        runner, "validate_gate_capability", lambda repo, gate, manifest, workspace=None: {
            "valid": True, "gate": gate, "errors": []
        }
    )
    monkeypatch.setattr(
        runner, "run_gate", lambda repo, gate, manifest, dry_run=False: {
            "status": "PASS", "evidence": True
        }
    )
    result = run_gauntlet(
        GauntletConfig(tmp_path / "workspace", tmp_path / "out", tmp_path, ("3",))
    )
    assert result["requested_status"] == "INCOMPLETE"
    assert result["certification_status"] == "INCOMPLETE"
    assert result["unmeasured_gate_count"] > 0


def test_strict_gate_validation_rejects_incomplete_lifecycle() -> None:
    record = {
        "gate": "7",
        "status": "PASS",
        "checkpoint_count": 1,
        "continuous_monitor": False,
        "evidence": True,
    }
    assert _validate_gate_record("7", record)["valid"] is False


def test_gate_validation_rejects_nonfinite_and_mismatched_evidence() -> None:
    assert not _validate_gate_record("1", {
        "gate": "2", "status": "PASS", "evidence": True,
    })["valid"]


def test_validator_rejects_gate8_arbitrary_denominator() -> None:
    record = {
        "gate": "8", "status": "PASS", "resolved": 110,
        "wrapper_total": 597, "resolved_traced": 110, "traced_total": 597,
        "candidate_inventory": [],
    }
    assert not _validate_gate_record("8", record)["valid"]


def test_validator_rejects_gate8_duplicate_and_fabricated_inventory() -> None:
    candidate = {
        "source_file": "web/a.ts",
        "location": 10,
        "wrapper_identity": "api.get",
        "binding_provenance": "direct",
        "declaration_only": False,
        "resolved": True,
        "resolution_evidence": "trace:web/a.ts:10:api.get",
    }
    record = {
        "gate": "8", "status": "PASS", "resolved": 110,
        "wrapper_total": 235, "resolved_traced": 110, "traced_total": 235,
        "candidate_inventory": [candidate, candidate],
    }
    assert not _validate_gate_record("8", record)["valid"]


def test_validator_rejects_gate8_empty_entries_and_count_mismatch() -> None:
    record = {
        "gate": "8", "status": "PASS", "resolved": 110,
        "wrapper_total": 235, "resolved_traced": 110, "traced_total": 235,
        "candidate_inventory": [{}] * 235,
    }
    assert not _validate_gate_record("8", record)["valid"]


def test_gate8_provenance_keeps_unresolved_candidates_in_denominator() -> None:
    inventory = [
        {
            "source_file": "web/client.ts", "location": 10,
            "wrapper_identity": "api.get", "endpoint": "/items",
            "declaration_only": False, "resolved": True,
        },
        {
            "source_file": "web/client.ts", "location": 20,
            "wrapper_identity": "useOrders", "endpoint": "/orders",
            "declaration_only": False, "resolved": True,
        },
        {
            "source_file": "web/unused.ts", "location": 4,
            "wrapper_identity": "api.delete", "endpoint": "",
            "declaration_only": True, "resolved": False,
        },
    ]
    provenance = gate8_inventory_provenance(inventory)
    assert provenance["source_candidates"] == 3
    assert provenance["resolved"] == 2
    assert provenance["unresolved"] == 1
    assert provenance["resolved_non_hook"] == 1
    assert provenance["endpoint_bearing_non_hook"] == 1
    assert provenance["denominator_is_resolution_independent"] is True


def test_gate8_provenance_detects_duplicate_identity_without_fabricating_count() -> None:
    item = {
        "source_file": "web/client.ts", "location": 10,
        "wrapper_identity": "api.get", "endpoint": "/items",
        "declaration_only": False, "resolved": True,
    }
    provenance = gate8_inventory_provenance([item, dict(item)])
    assert provenance["source_candidates"] == 2
    assert provenance["duplicate_identities"] == 1


def test_validator_rejects_resolution_filtered_circular_denominator() -> None:
    candidate = {
        "source_file": "web/client.ts", "location": 10,
        "wrapper_identity": "api.get", "binding_provenance": "direct",
        "declaration_only": False, "resolved": True,
        "resolution_evidence": "trace:web/client.ts:10:api.get",
    }
    record = {
        "gate": "8", "status": "PASS", "resolved": 235,
        "wrapper_total": 235, "resolved_traced": 235, "traced_total": 235,
        "candidate_inventory": [dict(candidate, location=index + 1)
                                for index in range(235)],
    }
    assert not _validate_gate_record("8", record)["valid"]


def test_gate8_source_verification_rejects_wrong_identity_and_accepts_source_line(
    tmp_path: Path,
) -> None:
    source = tmp_path / "client.ts"
    source.write_text("export const api = { get: () => fetch('/items') };\n", encoding="utf-8")
    candidate = {
        "source_file": "client.ts", "location": 1, "wrapper_identity": "api.get",
        "http_method": "GET", "binding_provenance": "direct",
        "resolved": False, "resolution_reason": "not_invoked",
        "resolution_evidence": "declaration:client.ts:1",
    }
    assert verify_gate8_source_records(tmp_path, [candidate])["complete"] is True
    wrong = dict(candidate, wrapper_identity="api.post")
    result = verify_gate8_source_records(tmp_path, [wrong])
    assert result["complete"] is False
    assert result["invalid"] == ["identity:client.ts:1:api.post"]


def test_gate8_unresolved_identity_does_not_require_endpoint_metadata(tmp_path: Path) -> None:
    import hashlib

    source = tmp_path / "client.ts"
    source.write_text("const api = { get: () => unknownTransport('/items') };\n", encoding="utf-8")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    candidate = {
        "source_file": "client.ts", "location": 1, "wrapper_identity": "api.get",
        "http_method": "", "endpoint": "", "binding_provenance": "direct",
        "confidence": "via-import", "resolved": False,
        "resolution_reason": "unknown_transport", "resolution_evidence": "unresolved:client.ts:1",
    }
    result = verify_gate8_source_records(tmp_path, [candidate], {"client.ts": digest})
    assert result["complete"] is True


def test_gate8_resolved_identity_requires_method_and_endpoint(tmp_path: Path) -> None:
    import hashlib

    source = tmp_path / "client.ts"
    source.write_text("const api = { get: () => fetch('/items') };\n", encoding="utf-8")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    candidate = {
        "source_file": "client.ts", "location": 1, "wrapper_identity": "api.get",
        "http_method": "", "endpoint": "", "binding_provenance": "direct",
        "confidence": "direct", "resolved": True,
        "resolution_evidence": "trace:client.ts:1:api.get",
    }
    result = verify_gate8_source_records(tmp_path, [candidate], {"client.ts": digest})
    assert result["complete"] is False
    assert result["invalid"] == ["resolved_evidence:client.ts:1:api.get"]


def test_validator_rejects_unsupported_412_claim_without_source_evidence() -> None:
    candidate = {
        "source_file": "web/client.ts", "location": 10,
        "wrapper_identity": "api.get", "binding_provenance": "direct",
        "declaration_only": False, "resolved": True,
        "resolution_evidence": "trace:web/client.ts:10:api.get",
    }
    record = {
        "gate": "8", "status": "PASS", "resolved": 110,
        "wrapper_total": 412, "resolved_traced": 110, "traced_total": 412,
        "candidate_inventory": [dict(candidate, location=index + 1)
                                for index in range(412)],
    }
    assert not _validate_gate_record("8", record)["valid"]


def test_validator_rejects_gate14_fake_parity() -> None:
    record = {
        "gate": "14", "status": "PASS",
        "exact_residual": {
            "file": "backend/onyx/server/manage/sso/api.py", "line": 121,
            "status": "confirmed_break",
            "producer": "backend/onyx/server/playground.py",
            "symbol": "restrict_in_playground",
            "reason": "missing required argument 'reason'",
        },
        "other_breaks": [], "cold_parity": True, "semantic_parity": True,
    }
    assert not _validate_gate_record("14", record)["valid"]


def test_validator_rejects_gate14_flags_without_raw_payloads() -> None:
    record = {
        "gate": "14", "status": "PASS",
        "exact_residual": {
            "file": "backend/onyx/server/manage/sso/api.py", "line": 121,
            "status": "confirmed_break", "producer": "backend/onyx/server/playground.py",
        },
        "other_breaks": [], "cold_parity": True, "semantic_parity": True,
    }
    assert not _validate_gate_record("14", record)["valid"]


def test_validator_rejects_gate15_unchanged_relationships() -> None:
    state = {"status": "PASS", "relationships": ["ownership:web->service"]}
    record = {
        "gate": "15", "status": "PASS",
        "scenarios": {
            name: {"status": "PASS", "before": state, "changed": state,
                   "cold": state, "restored": state}
            for name in ("typescript_alias", "nextjs_proxy", "dockerfile")
        },
        "global_invalidation_s": 1, "clean_revert_s": 1,
    }
    assert not _validate_gate_record("15", record)["valid"]


def test_validator_rejects_gate15_slow_restoration() -> None:
    states = {
        "before": {"status": "PASS", "relationships": ["edge:old"] , "wall_s": 1},
        "changed": {
            "status": "PASS", "relationships": ["edge:new"], "wall_s": 120,
        },
        "cold": {"status": "PASS", "relationships": ["edge:new"], "wall_s": 200},
        "restored": {
            "status": "PASS", "relationships": ["edge:old"], "wall_s": 5.0,
        },
    }
    scenario = {
        "status": "PASS",
        **states,
        "relationship_transition": {
            "removed": ["edge:old"], "added": ["edge:new"],
            "cold_matches_changed": True, "restored_matches_before": True,
            "required_prefixes": ["edge:"],
        },
        "analysis_invocations": 4,
    }
    record = {
        "gate": "15", "status": "PASS",
        "scenarios": {
            name: scenario for name in ("typescript_alias", "nextjs_proxy", "dockerfile")
        },
        "fixture_preflight": {"status": "PASS"},
        "global_invalidation_s": 120, "clean_revert_s": 1,
    }
    assert not valid_gate_evidence("15", record)


def test_gate15_transition_rejects_missing_relationships() -> None:
    state = {"status": "FAIL", "error": "analysis failed"}
    with pytest.raises(ValueError, match="no relationships"):
        _relationship_transition(state, state, state, state)


def test_gate14_adapter_repairs_final_consumer_and_restores_bytes(tmp_path: Path) -> None:
    producer = tmp_path / "backend/onyx/server/playground.py"
    _write(
        producer,
        "class PlaygroundRestrictedFeature: ...\n\n"
        "def restrict_in_playground(feature: PlaygroundRestrictedFeature, *, "
        "block_reads: bool = False) -> None:\n    return None\n",
    )
    original_producer = producer.read_bytes()
    hooks = tmp_path / "backend/ee/onyx/server/features/hooks/api.py"
    _write(hooks, "value = 1\n")
    consumer = tmp_path / "backend/onyx/server/consumer.py"
    _write(
        consumer,
        "from backend.onyx.server.playground import restrict_in_playground\n"
        "restrict_in_playground(feature)\n",
    )
    sso = tmp_path / "backend/onyx/server/manage/sso/api.py"
    _write(
        sso,
        "from backend.onyx.server.playground import restrict_in_playground\n"
        + "\n" * 119
        + "restrict_in_playground(feature)\n",
    )
    _git_fixture(tmp_path)
    result = gate_n_minus_one(tmp_path)
    assert result["status"] == "PASS", result
    assert result["zero_residual_confirmed"] is True
    assert result["final_repair_payload"]["overall_status"] == "compatible"
    assert result["repair_evidence"]["restoration_ok"] is True
    assert producer.read_bytes() == original_producer


def test_gate15_relationships_are_from_current_production_analysis(tmp_path: Path) -> None:
    _write(tmp_path / "web/tsconfig.json", json.dumps({
        "compilerOptions": {"paths": {"@lib/*": ["./lib/*"]}},
    }))
    _write(tmp_path / "web/lib/svc.ts", "export const svc = () => 'ok';\n")
    _write(tmp_path / "web/src/lib/svc.ts", "export const svc = () => 'ok';\n")
    _write(tmp_path / "web/src/use.ts", "import { svc } from '@lib/svc';\nsvc();\n")
    route = tmp_path / "web/app/api/[...path]/route.ts"
    _write(route, "export async function GET() { return fetch('/api/x'); }\n")
    _write(
        tmp_path / "backend/api.py",
        "from fastapi import FastAPI\napp = FastAPI()\n"
        "@app.get('/api/x')\ndef x(): return {}\n"
        "@app.get('/api-v2/x')\ndef x_v2(): return {}\n",
    )
    _write(tmp_path / "services/api/Dockerfile", "FROM python:3.12\nWORKDIR old\n")
    (tmp_path / "services/api/old").mkdir(parents=True)
    (tmp_path / "services/api/new").mkdir(parents=True)
    _git_fixture(tmp_path)

    graph, _, _ = ensure_graph_state(tmp_path, persist_cache=False)
    original = _collect_relationships(tmp_path, graph)
    assert original

    (tmp_path / "web/tsconfig.json").write_text(json.dumps({
        "compilerOptions": {"paths": {"@lib/*": ["./src/lib/*"]}},
    }), encoding="utf-8")
    invalidate_cached_graph_state(tmp_path)
    graph, _, _ = ensure_graph_state(tmp_path, persist_cache=False)
    alias_changed = _collect_relationships(tmp_path, graph)
    assert set(original) != set(alias_changed)
    with tempfile.TemporaryDirectory() as cold_dir:
        cold = Path(cold_dir) / "repo"
        shutil.copytree(tmp_path, cold, ignore=shutil.ignore_patterns(".git", ".blastradius"))
        cold_graph, _, _ = ensure_graph_state(cold, persist_cache=False)
        assert _collect_relationships(cold, cold_graph) == alias_changed
    (tmp_path / "web/tsconfig.json").write_text(json.dumps({
        "compilerOptions": {"paths": {"@lib/*": ["./lib/*"]}},
    }), encoding="utf-8")
    invalidate_cached_graph_state(tmp_path)
    graph, _, _ = ensure_graph_state(tmp_path, persist_cache=False)
    assert _collect_relationships(tmp_path, graph) == original


def test_gate15_real_subprocess_scenarios_pass_runner_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "web/tsconfig.json", json.dumps({
        "compilerOptions": {"paths": {"@lib/*": ["./lib/*"]}},
    }))
    _write(tmp_path / "web/lib/svc.ts", "export const svc = () => 'old';\n")
    _write(tmp_path / "web/src/lib/svc.ts", "export const svc = () => 'new';\n")
    _write(tmp_path / "web/src/use.ts", "import { svc } from '@lib/svc';\nsvc();\n")
    _write(
        tmp_path / "web/app/api/[...path]/route.ts",
        "import { INTERNAL_URL } from \"@/lib/constants\";\n"
        "export async function GET(request: NextRequest, props: "
        "{ params: Promise<{ path: string[] }> }) {\n"
        "  const params = await props.params;\n"
        "  return handleRequest(request, params.path);\n"
        "}\n"
        "async function handleRequest(request: NextRequest, path: string[]) {\n"
        "  const backendUrl = new URL(`${INTERNAL_URL}/${path.join(\"/\")}`);\n"
        "  return fetch(backendUrl);\n"
        "}\n",
    )
    _write(
        tmp_path / "web/src/lib/constants.ts",
        "export const INTERNAL_URL = 'http://localhost:8080';\n",
    )
    _write(
        tmp_path / "backend/api.py",
        "from fastapi import FastAPI\nfrom helper import helper_value\n"
        "app = FastAPI()\n"
        "@app.get('/api/x')\ndef x(): return {'value': helper_value()}\n"
        "@app.get('/api-v2/x')\ndef x_v2(): return {'value': helper_value()}\n",
    )
    _write(tmp_path / "backend/old/helper.py", "def helper_value(): return 'old'\n")
    _write(tmp_path / "backend/new/helper.py", "def helper_value(): return 'new'\n")
    _write(tmp_path / "backend/Dockerfile", "FROM python:3.12\nWORKDIR old\n")
    _write(tmp_path / ".devcontainer/Dockerfile", "FROM python:3.12\nWORKDIR .\n")
    (tmp_path / "backend/old").mkdir(parents=True, exist_ok=True)
    (tmp_path / "backend/new").mkdir(parents=True, exist_ok=True)
    for index in range(100):
        (tmp_path / f"backend/irrelevant_{index}").mkdir(parents=True, exist_ok=True)
    _git_fixture(tmp_path)

    measurement = _checked(tmp_path)
    assert measurement["status"] == "PASS"
    assert measurement["relationships"] == measurement["payload"]["relationships"]
    ordinary_measurement = _check(tmp_path)
    assert ordinary_measurement["status"] == "PASS"
    assert "relationships" not in ordinary_measurement["payload"]
    assert _production_dockerfile(tmp_path) == tmp_path / "backend/Dockerfile"

    with tempfile.TemporaryDirectory(
        prefix="br_gate15_test_", dir=tempfile.gettempdir()
    ) as evidence:
        monkeypatch.setenv("BLASTRADIUS_GATE15_EVIDENCE_DIR", evidence)
        record = gate_config(tmp_path)
    assert record["status"] == "PASS", record
    phases = list(record["scenarios"].values())
    assert record["global_invalidation_s"] == max(p["changed"]["wall_s"] for p in phases)
    assert record["clean_revert_s"] == max(p["restored"]["wall_s"] for p in phases)
    docker = record["scenarios"]["dockerfile"]
    for phase, target in (("before", "old"), ("changed", "new"), ("restored", "old")):
        assert any(
            item.startswith("ownership:") and item.endswith(f"->backend/{target}")
            for item in docker[phase]["relationships"]
        )
    assert _validate_gate_record("15", record)["valid"]
    assert all(
        scenario["analysis_invocations"] == 4
        for scenario in record["scenarios"].values()
    )
    assert all(
        scenario["descriptor"]["original_sha256"]
        for scenario in record["fixture_preflight"]["scenarios"].values()
    )
    for scenario in record["scenarios"].values():
        transition = scenario["relationship_transition"]
        assert transition["removed"]
        assert transition["added"]
        assert transition["cold_matches_changed"] is True
        assert transition["restored_matches_before"] is True


def test_gate15_preflight_constructs_missing_alias_target(tmp_path: Path) -> None:
    _write(tmp_path / "web/tsconfig.json", json.dumps({
        "compilerOptions": {"paths": {"@tests/*": ["./tests/*"]}},
    }))
    _write(tmp_path / "web/tests/setup/util.ts", "export const util = 1;\n")
    _write(tmp_path / "web/src/use.ts", "import { util } from '@tests/setup/util';\nutil;\n")
    preflight = gate15_fixture_preflight(tmp_path)
    alias = preflight["scenarios"]["typescript_alias"]
    assert preflight["status"] == "BLOCKED"
    assert alias["status"] == "PASS"
    assert alias["selected"]["mode"] == "construct_in_disposable"
    assert alias["selected"]["alternative_target"] == "./src/tests/*"


def test_gate15_preflight_skips_unsuitable_first_dockerfile(tmp_path: Path) -> None:
    _write(tmp_path / ".devcontainer/Dockerfile", "FROM python:3.12\nWORKDIR /app\n")
    _write(tmp_path / "backend/Dockerfile", "FROM python:3.12\nWORKDIR /app\n")
    _write(
        tmp_path / "backend/api.py",
        "from fastapi import FastAPI\napp = FastAPI()\n"
        "@app.get('/health')\ndef health(): return {}\n",
    )
    (tmp_path / "backend/service").mkdir(parents=True)
    _write(tmp_path / "backend/service/app.py", "value = 1\n")
    preflight = gate15_fixture_preflight(tmp_path)
    assert preflight["scenarios"]["dockerfile"]["status"] == "PASS"
    assert preflight["scenarios"]["dockerfile"]["selected"] == "backend/Dockerfile"

def test_validator_rejects_gate15_missing_or_blocked_scenarios() -> None:
    record = {
        "gate": "15", "status": "PASS",
        "scenarios": {
            "typescript_alias": {"status": "PASS"},
            "nextjs_proxy": {"status": "BLOCKED"},
        },
        "global_invalidation_s": 1, "clean_revert_s": 1,
    }
    assert not _validate_gate_record("15", record)["valid"]
    assert not _validate_gate_record("1", {
        "gate": "1", "status": "PASS", "evidence": True, "wall_s": float("nan"),
    })["valid"]


def test_manifest_is_not_double_counted_in_harness_fingerprint(tmp_path: Path) -> None:
    harness = tmp_path / "benchmarks" / "onyx_gauntlet"
    harness.mkdir(parents=True)
    (harness / "manifest.json").write_text("{}", encoding="utf-8")
    (harness / "runner.py").write_text("pass", encoding="utf-8")
    records = _file_records(tmp_path, (harness,))
    assert [item["path"] for item in records] == ["benchmarks/onyx_gauntlet/runner.py"]


def test_workspace_rejects_symlink_destination(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(source, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks unavailable")
    with pytest.raises(PermissionError, match="symlink"):
        prepare_workspace(source, link)


def test_storage_monitor_records_a_real_sample(tmp_path: Path) -> None:
    cache = tmp_path / ".blastradius"
    cache.mkdir()
    with StorageMonitor(tmp_path, interval_s=0.001) as monitor:
        (cache / "cache.sqlite").write_bytes(b"cache")
    summary = monitor.summary()
    assert summary["sample_count"] > 0
    assert summary["peak_total_bytes"] >= 5


def test_process_timeout_is_classified_and_cleaned(tmp_path: Path) -> None:
    result = run_json_process(
        ["python", "-c", "import time; time.sleep(2)"], cwd=tmp_path, timeout_s=0.05
    )
    assert result["status"] == "TIMEOUT"
    assert result["cleanup"] == "process-tree-terminated"


def test_process_rejects_stdout_contamination(tmp_path: Path) -> None:
    result = run_json_process(
        ["python", "-c", 'print("banner"); print("{\\\"ok\\\": true}")'],
        cwd=tmp_path, timeout_s=5,
    )
    assert result["status"] == "FAIL"
    assert "invalid JSON" in result["error"]


def test_direct_repair_write_is_journaled_and_restored(tmp_path: Path) -> None:
    source = tmp_path / "backend" / "module.py"
    source.parent.mkdir()
    original = bytes((239, 187, 191)) + "value = 'é'\r\n".encode()
    source.write_bytes(original)
    _write_modified(tmp_path, source, b"value = 2\n")
    assert source.read_bytes() == b"value = 2\n"
    _restore(tmp_path)
    assert source.read_bytes() == original


def test_direct_repair_rejects_outside_path(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_bytes(b"original")
    with pytest.raises(ValueError, match="outside owned repository"):
        _write_modified(repo, outside, b"changed")
    assert outside.read_bytes() == b"original"
