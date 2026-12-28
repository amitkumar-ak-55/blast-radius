"""Fail-closed structural checks for permanent gate evidence."""

from __future__ import annotations

import hashlib
from pathlib import Path
from collections.abc import Mapping
from typing import Any

GATE8_SOURCE_DENOMINATOR = 412
GATE8_MIN_RESOLVED = 110
GATE8_METHODOLOGY_VERSION = "gate8-source-v3"
GATE8_INVENTORY_FINGERPRINT = "46f11c5ce5c62523aaa70f58ed0d0da125423439b48696858dbcddcbe944fb2e"
GATE8_SOURCE_HASH_FINGERPRINT = "2bf3098d2c58217c5106771205a3c9f204382ebf850b24bb1e5a5c16840ff907"


def gate8_inventory_provenance(inventory: list[dict[str, Any]]) -> dict[str, int | bool]:
    """Summarize source inventory without using resolution to form its denominator."""
    identities: set[tuple[str, int, str]] = set()
    duplicate_identities = 0
    for item in inventory:
        key = (str(item.get("source_file", "")), int(item.get("location", 0)),
               str(item.get("wrapper_identity", "")))
        if key in identities:
            duplicate_identities += 1
        identities.add(key)
    resolved = sum(bool(item.get("resolved")) for item in inventory)
    endpoint_bearing = sum(bool(item.get("endpoint")) for item in inventory)
    resolved_non_hook = sum(
        bool(item.get("resolved"))
        and not str(item.get("wrapper_identity", "")).startswith("use")
        for item in inventory
    )
    return {
        "source_candidates": len(inventory),
        "declaration_only": sum(bool(item.get("declaration_only")) for item in inventory),
        "invocation_sites": sum(not bool(item.get("declaration_only")) for item in inventory),
        "endpoint_bearing": endpoint_bearing,
        "endpoint_bearing_non_hook": sum(
            bool(item.get("endpoint"))
            and not str(item.get("wrapper_identity", "")).startswith("use")
            for item in inventory
        ),
        "resolved": resolved,
        "unresolved": len(inventory) - resolved,
        "name_prefixed_hook_candidates": sum(
            str(item.get("wrapper_identity", "")).startswith("use") for item in inventory
        ),
        "resolved_non_hook": resolved_non_hook,
        "resolved_non_hook_endpoint": sum(
            bool(item.get("resolved"))
            and bool(item.get("endpoint"))
            and not str(item.get("wrapper_identity", "")).startswith("use")
            for item in inventory
        ),
        "duplicate_identities": duplicate_identities,
        "denominator_is_resolution_independent": True,
    }


def verify_gate8_source_records(
    repo: Path,
    inventory: list[dict[str, Any]],
    source_hashes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Verify candidate identity, hashes, and resolution-specific evidence."""
    checked = 0
    invalid: list[str] = []
    methods = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
    root = repo.resolve()
    for item in inventory:
        source = item.get("source_file")
        location = item.get("location")
        identity = item.get("wrapper_identity")
        method = item.get("http_method")
        provenance = item.get("binding_provenance")
        resolved = item.get("resolved") is True
        if not (
            isinstance(source, str) and isinstance(location, int)
            and isinstance(identity, str) and isinstance(provenance, str)
            and provenance in {"direct", "via-import"}
        ):
            invalid.append(f"metadata:{source}:{location}:{identity}")
            continue
        path = (root / source).resolve()
        if not path.is_file() or not path.is_relative_to(root):
            invalid.append(f"path:{source}")
            continue
        if source_hashes is not None:
            expected_hash = source_hashes.get(source)
            actual_hash = hashlib.sha256(path.read_bytes()).hexdigest()
            if not expected_hash or actual_hash != expected_hash:
                invalid.append(f"hash:{source}")
                continue
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError):
            invalid.append(f"read:{source}")
            continue
        if location < 1 or location > len(lines):
            invalid.append(f"line:{source}:{location}")
            continue
        window = lines[max(0, location - 4): min(len(lines), location + 4)]
        if identity.rsplit(".", 1)[-1] not in "\n".join(window):
            invalid.append(f"identity:{source}:{location}:{identity}")
            continue
        if resolved and (
            not isinstance(method, str) or method not in methods
            or not isinstance(item.get("endpoint"), str) or not item["endpoint"]
            or not isinstance(item.get("confidence"), str) or not item["confidence"]
            or not item.get("resolution_evidence", "").startswith("trace:")
        ):
            invalid.append(f"resolved_evidence:{source}:{location}:{identity}")
            continue
        if not resolved and not isinstance(item.get("resolution_reason"), str):
            invalid.append(f"unresolved_reason:{source}:{location}:{identity}")
            continue
        checked += 1
    return {"complete": checked == len(inventory) and not invalid, "checked": checked,
            "invalid": invalid}


def _valid_gate8_inventory(record: dict[str, Any]) -> bool:
    inventory = record.get("candidate_inventory")
    if not isinstance(inventory, list) or len(inventory) != record.get("wrapper_total"):
        return False
    identities: set[tuple[str, int, str]] = set()
    for item in inventory:
        if not isinstance(item, dict) or not item:
            return False
        source = item.get("source_file")
        location = item.get("location")
        identity = item.get("wrapper_identity")
        provenance = item.get("binding_provenance")
        evidence = item.get("resolution_evidence")
        source_sha256 = item.get("source_sha256")
        resolution_reason = item.get("resolution_reason")
        declared = item.get("declaration_only")
        resolved = item.get("resolved")
        if not (
            isinstance(source, str) and source
            and isinstance(location, int) and not isinstance(location, bool) and location > 0
            and isinstance(identity, str) and identity
            and isinstance(provenance, str) and provenance in {"direct", "via-import"}
            and isinstance(evidence, str) and evidence
            and isinstance(source_sha256, str) and len(source_sha256) == 64
            and isinstance(declared, bool)
            and isinstance(resolved, bool)
        ):
            return False
        key = (source, location, identity)
        if key in identities:
            return False
        identities.add(key)
        if resolved and not evidence.startswith("trace:"):
            return False
        if declared and not evidence.startswith("declaration:"):
            return False
        if not resolved and not declared and not evidence.startswith("unresolved:"):
            return False
        if not resolved and (not isinstance(resolution_reason, str) or not resolution_reason):
            return False
    from blastradius.fingerprints import digest_pairs
    from .runner import _digest_records

    sources = record.get("source_hashes")
    if not isinstance(sources, dict) or len(sources) != 3440 or record.get("source_count") != 3440:
        return False
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in sources.items()):
        return False
    if digest_pairs(sources.items()) != GATE8_SOURCE_HASH_FINGERPRINT:
        return False
    if _digest_records(inventory) != GATE8_INVENTORY_FINGERPRINT:
        return False
    resolved = sum(bool(item["resolved"]) for item in inventory)
    # A denominator made solely from successful traces can fabricate 100%
    # recall.  Historical Gate 8 has known unresolved candidates, so a
    # claimed perfect rate is invalid evidence even when the arithmetic fits.
    return (
        record.get("resolved") == resolved
        and record.get("wrapper_total") == GATE8_SOURCE_DENOMINATOR
        and record.get("inventory_methodology_version") == GATE8_METHODOLOGY_VERSION
        and record.get("candidate_fingerprint") == GATE8_INVENTORY_FINGERPRINT
        and record.get("source_inventory_fingerprint") == GATE8_SOURCE_HASH_FINGERPRINT
        and record.get("semantic_verification_complete") is True
        and isinstance(record.get("inventory_provenance"), dict)
        and record["inventory_provenance"].get("duplicate_identities") == 0
        and record["inventory_provenance"].get(
            "denominator_is_resolution_independent"
        ) is True
        and resolved >= GATE8_MIN_RESOLVED
        and resolved < len(inventory)
    )


def _semantic_parity(record: dict[str, Any]) -> bool:
    warm = record.get("warm_semantic_payload")
    cold = record.get("cold_semantic_payload")
    return isinstance(warm, dict) and isinstance(cold, dict) and warm == cold


def _docker_consumer_transition(scenario: dict[str, Any], preflight: dict[str, Any]) -> bool:
    descriptor = preflight.get("descriptor", {})
    if not isinstance(descriptor, dict):
        return False
    tokens = descriptor.get("relationship_tokens")
    if not isinstance(tokens, list):
        return False
    consumers = [t for t in tokens if isinstance(t, str) and t.endswith(".py")]
    if len(consumers) != 1:
        return False
    original = descriptor.get("original_relationship")
    changed = descriptor.get("alternative_relationship")
    if not isinstance(original, str) or not isinstance(changed, str) or original == changed:
        return False
    for phase, expected in (("before", original), ("changed", changed)):
        root = expected.rpartition("->")[2]
        records = scenario[phase]["relationships"]
        owners = {r for r in records if r.startswith("ownership:")}
        if not root or owners != {f"ownership:{consumers[0]}->{root}"}:
            return False
    return True


def _valid_config_scenario(value: object) -> bool:
    if not isinstance(value, dict) or value.get("status") != "PASS":
        return False
    states = [value.get(name) for name in ("before", "changed", "cold", "restored")]
    if not all(isinstance(state, dict) and state.get("status") == "PASS" for state in states):
        return False
    relationships = [state.get("relationships") for state in states]
    if not all(
        isinstance(item, list) and item and all(isinstance(rel, str) and rel for rel in item)
        for item in relationships
    ):
        return False
    changed = value["changed"]
    restored = value["restored"]
    if not (
        type(changed.get("wall_s")) in (int, float)
        and 0 <= changed["wall_s"] <= 120
        and type(restored.get("wall_s")) in (int, float)
        and 0 <= restored["wall_s"] < 5
    ):
        return False
    before, changed, cold, restored = (set(item) for item in relationships)
    removed = before - changed
    added = changed - before
    transition = value.get("relationship_transition")
    return bool(
        before != changed and removed and added
        and before == restored and changed == cold
        and isinstance(transition, dict)
        and transition.get("removed") == sorted(removed)
        and transition.get("added") == sorted(added)
        and transition.get("cold_matches_changed") is True
        and transition.get("restored_matches_before") is True
        and isinstance(transition.get("required_prefixes"), list)
        and transition["required_prefixes"]
        and any(
            isinstance(prefix, str) and any(item.startswith(prefix) for item in removed)
            for prefix in transition["required_prefixes"]
        )
        and any(
            isinstance(prefix, str) and any(item.startswith(prefix) for item in added)
            for prefix in transition["required_prefixes"]
        )
        and value.get("analysis_invocations") == 4
    )


_REQUIRED: dict[str, tuple[str, ...]] = {
    "1": ("containment", "synthetic_entries", "views"),
    "2": ("measurements",),
    "3": ("warm", "clean"),
    "4": ("warm", "cold", "breaks", "files", "parity", "semantic_parity"),
    "5": ("sessions", "max_call_s"),
    "6": ("payload", "wall_s"),
    "7": ("checkpoints", "peak_total_bytes", "settled_total_bytes"),
    "8": ("resolved", "traced_total"),
    "9": ("inventory", "observed", "missing", "unexpected", "measurement"),
    "10": ("required", "optional", "required_breaks", "optional_breaks"),
    "11": ("warm", "cold", "breaks", "parity", "semantic_parity"),
    "12": ("historical_replays",),
    "13": ("full_bytes", "compact_bytes", "reduction", "same_totals"),
    "14": ("result", "breaks", "external_application_wall_s"),
    "15": ("changed", "restored"),
    "16": ("sessions", "max_call_s"),
    "17": ("traps",),
}


def cold_resources_valid(resources: dict[str, Any]) -> bool:
    """Require observed cold process and directory measurements."""
    import sys

    peak = resources.get("peak_working_set_bytes")
    return (
        resources.get("empty_cache") is True and resources.get("samples", 0) > 0
        and resources.get("errors") == []
        and 0 <= resources["settled_bytes"] <= resources["sampled_peak_bytes"]
        and (sys.platform not in {"win32", "linux"} or (
            type(peak) is int and peak > 0 and peak == max(resources["peak_by_pid"].values())
        ))
    )


def valid_gate_evidence(gate: str, record: dict[str, Any]) -> bool:
    """Require actual per-gate measurements rather than arbitrary PASS flags."""
    required = _REQUIRED.get(gate)
    if required is None or any(key not in record for key in required):
        return False
    from . import release_controls as controls
    from .graph_checks import valid_rows, warm_valid

    if gate == "1":
        if not controls.probes_valid(record.get("probes", {})):
            return False
        views = record["views"]
        return record["containment"] is True and record["synthetic_entries"] == 41851 and (
            isinstance(views, dict) and set(views) == {"summary", "evidence", "patch"}
            and all(isinstance(value, dict) and 0 <= value.get("wall_s", 999) < 2.5
                    for value in views.values())
        )
    if gate == "2":
        from .gates import _signature_valid

        values = record["measurements"]
        return (
            isinstance(values, dict) and set(values) == {"first", "second", "dirty"}
            and all(
                isinstance(v, dict) and type(v.get("wall_s")) in (int, float)
                and cold_resources_valid(v.get("resources", {}))
                and 0 <= v["wall_s"] < 240 and isinstance(v.get("payload"), dict)
                for v in values.values()
            )
            and all(
                values[key].get("returncode") == 0
                and values[key]["payload"].get("nodes", 0) > 0
                and values[key]["payload"].get("edges", 0) > 0
                for key in ("first", "second")
            )
            and values["dirty"].get("returncode") == 1
            and _signature_valid(values["dirty"]["payload"])
        )
    if gate == "3":
        return (
            warm_valid(record.get("diagnostic", {}))
            and len(record["warm"]) == len(record["clean"]) == 3
            and all(
                isinstance(v, dict) and v.get("returncode") == 0 and v.get("status") == "PASS"
                and type(v.get("wall_s")) in (int, float) and 0 <= v["wall_s"] < 5
                and isinstance(v.get("payload"), dict) and v["payload"]
                for v in [*record["warm"], *record["clean"]]
            )
            and all(v["payload"].get("findings") == [] for v in record["clean"])
        )
    if gate in {"4", "11"}:
        warm, cold = record["warm"], record["cold"]
        if not (controls.measured(warm) and controls.measured(cold)
                and 0 <= warm["wall_s"] < 30
                and warm["payload"]["result"] == cold["payload"]["result"]):
            return False
        if gate == "11":
            repaired = record.get("repaired", {})
            return (controls.measured(repaired) and not controls.sites(repaired)
                    and set(controls.HTTP).issubset(controls.sites(warm)))
        from .gate_slice import exact_sites

        return exact_sites(warm) and exact_sites(cold)
    if gate in {"5", "16"}:
        from .mcp_probe import session_valid

        sessions = record["sessions"]
        views = ["summary", "evidence", "patch"]
        return isinstance(sessions, list) and len(sessions) == 3 and all(
            session_valid(item, gate if not i else "", views[i:] + views[:i])
            for i, item in enumerate(sessions)
        ) and 0 <= record["max_call_s"] < 30
    if gate == "6":
        return (
            isinstance(record["payload"], dict)
            and valid_rows(record["payload"])
        )
    if gate == "7":
        from .gates import _signature_valid

        edits = record.get("dirty_edits", [])
        active = record.get("active_samples", [])
        return (
            [row.get("label") for row in record["checkpoints"]] == [
                "cold_build", "signature_change", "five_dirty_edits",
                "clean_revert", "mcp_sessions", "final_shutdown",
            ]
            and 0 < record["peak_total_bytes"] <= 52428800
            and all(0 < row["total_bytes"] <= record["peak_total_bytes"]
                    and row["sample_count"] > 0 for row in record["checkpoints"])
            and len(active) == 3
            and all(0 < row["session_bytes"] < 200000 for row in active)
            and not record["checkpoints"][-1]["session_files"]
            and record.get("sampling_errors") == []
            and len(edits) == 5
            and all(
                item.get("returncode") == 0
                and _signature_valid(item.get("payload", {}).get("result", {}), i)
                for i, item in enumerate([record.get("signature", {}), *edits])
            )
        )
    if gate == "8":
        return (
            isinstance(record.get("resolved"), int)
            and isinstance(record.get("wrapper_total"), int)
            and record["wrapper_total"] == GATE8_SOURCE_DENOMINATOR
            and _valid_gate8_inventory(record)
            and 0 <= record["resolved"] <= record["wrapper_total"]
            and isinstance(record.get("traced_total"), int)
            and record["traced_total"] >= record.get("resolved_traced", 0)
            and record.get("resolved_traced", 0) >= record["resolved"]
        )
    if gate == "9":
        from .gate_slice import exact_sites, pinned_sites

        return (
            record["expected_sites"] == record["observed_sites"] == record["full_repository_sites"]
            == 55 and record["expected_files"] == record["full_repository_files"] == 29
            and sorted(map(tuple, record["inventory"])) == pinned_sites()
            and sorted(map(tuple, record["observed"])) == sorted(
                pinned_sites() + [("backend/onyx/utils/datetime.py", 26)]
            )
            and not record["missing"] and not record["external_unexpected"]
            and record["independent"] is True and exact_sites(record["measurement"])
        )
    if gate == "10":
        return (all(controls.measured(record.get(key, {}))
                    for key in ("required", "optional", "repaired"))
                and sorted(controls.sites(record["required"])) == sorted(controls.JSX)
                and not controls.sites(record["optional"])
                and not controls.sites(record["repaired"]))
    if gate == "12":
        replays = record["historical_replays"]
        return len(replays) == 3 and all(item.get("status") == "PASS" for item in replays)
    if gate == "13":
        comparisons = record.get("comparisons")
        return (
            record["same_totals"] is True
            and record["reduction"] >= 15
            and isinstance(comparisons, dict)
            and set(comparisons) == {"3500", "20000"}
            and comparisons["20000"].get("same_totals") is True
            and comparisons["20000"].get("reduction", 0) >= 15
            and comparisons["3500"].get("same_totals") is True
        )
    if gate == "14":
        return (
            isinstance(record.get("exact_residual"), dict)
            and record["exact_residual"].get("file", "").endswith(
                "backend/onyx/server/manage/sso/api.py"
            )
            and record["exact_residual"].get("line") == 121
            and record["exact_residual"].get("status") == "confirmed_break"
            and record["exact_residual"].get("producer", "").endswith(
                "backend/onyx/server/playground.py"
            )
            and record["exact_residual"].get("symbol") == "restrict_in_playground"
            and record.get("other_breaks") == []
            and _semantic_parity(record)
            and record.get("zero_residual_confirmed") is True
            and isinstance(record.get("final_repair_payload"), dict)
            and record.get("final_scope_ok") is True
            and record["final_repair_payload"].get("overall_status")
            in {"compatible", "indeterminate"}
            and record.get("final_scope_ok") is True
            and not any(
                item.get("status") == "confirmed_break"
                for item in record["final_repair_payload"].get("findings", [])
                if isinstance(item, dict)
            )
            and record.get("repair_evidence", {}).get("restoration_ok") is True
            and isinstance(record.get("external_application_wall_s"), (int, float))
            and record["external_application_wall_s"] < 30
        )
    if gate == "15":
        scenarios = record.get("scenarios", {})
        preflight_scenarios = record.get("fixture_preflight", {}).get("scenarios", {})
        required = {"typescript_alias", "nextjs_proxy", "dockerfile"}
        return (
            isinstance(scenarios, dict)
            and set(scenarios) == required
            and all(_valid_config_scenario(scenarios[name]) for name in required)
            and _docker_consumer_transition(
                scenarios["dockerfile"], preflight_scenarios.get("dockerfile", {})
            )
            and record.get("fixture_preflight", {}).get("status") == "PASS"
            and all(
                isinstance(preflight_scenarios.get(name, {}).get("descriptor"), dict)
                and isinstance(
                    preflight_scenarios[name]["descriptor"].get("original_sha256"), str
                )
                for name in required
            )
            and record.get("global_invalidation_s", 0) <= 120
            and record.get("clean_revert_s", 0) < 5
        )
    if gate == "17":
        traps = record["traps"]
        return set(traps) == {"defaulted", "shadowing", "body_only", "typed_tsx_children",
                              "dynamic_http_method", "positive_control"} and controls.traps_valid(
            traps
        )
    return False
