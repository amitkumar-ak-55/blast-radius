"""Pinned contract anchors and isolated integrity probes."""
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


def traps_valid(traps: dict[str, Any]) -> bool:
    for name, values in traps.items():
        warm = values.get("warm", {})
        if not measured(warm):
            return False
        if name == "positive_control":
            if not any(
                finding.get("file") == "backend/onyx/utils/datetime.py"
                and finding.get("line") == 21 and finding.get("status") == "confirmed_break"
                and "get_window_start" in str(finding)
                for finding in warm["payload"]["result"]["findings"]
            ):
                return False
            continue
        cold = values.get("cold", {})
        if (not measured(cold) or sites(warm) or not 0 <= warm.get("wall_s", 999) < 30
                or warm["payload"]["result"] != cold["payload"]["result"]):
            return False
    return "positive_control" in traps
PROBES = (
    "test_v13_scale_and_cache::test_awaited_params_proxy_provenance_and_adversarial_traps",
    "test_fix7c_proxy_provenance::test_proxy_provenance_negative_traps",
    "test_fix7b_differential::test_removed_dependency_lambdas_transitive_and_aliases",
    "test_fix7u_contract_parity::test_7ub_consumer_import_removed_and_local_rebind",
    "test_fix7_phase_j_to_n::test_7j_lock_preserves_cache_and_corruption_recovers",
    "test_fix7a_storage_and_load::test_persist_cache_false_strict_readonly",
    "test_v13_scale_and_cache::test_unborn_head_git_init_repo_is_indeterminate_and_strict_fails",
    "test_v13_release_candidate_performance::test_rc_file_hashing_same_length_restored_mtime_detected",
)
JSX = (
    ("web/src/app/admin/bots/SlackBotTable.tsx", 127),
    ("web/src/app/admin/bots/[bot-id]/SlackChannelConfigsTable.tsx", 180),
    ("web/src/app/admin/documents/feedback/DocumentFeedbackTable.tsx", 166),
    ("web/src/app/admin/documents/sets/page.tsx", 354),
    ("web/src/app/ee/admin/performance/query-history/QueryHistoryTable.tsx", 245),
    ("web/src/app/ee/admin/performance/query-history/QueryHistoryTable.tsx", 370),
    ("web/src/app/ee/admin/standard-answer/page.tsx", 336),
)
HTTP = (
    ("web/src/views/settings/PATModal.tsx", 418),
    ("web/src/views/settings/ThirdPartyAccessSettings.tsx", 126),
)


def integrity_probes() -> dict[str, Any]:
    """Run the selected offline probes in one process before repository indexing."""
    with tempfile.TemporaryDirectory(prefix="br_integrity_") as tmp:
        report = Path(tmp) / "probes.xml"
        cmd = [sys.executable, "-m", "pytest", "-q", "--basetemp", str(Path(tmp) / "work"),
               "--junitxml", str(report)]
        cmd.extend("tests/" + node.replace("::", ".py::") for node in PROBES)
        proc = subprocess.run(cmd, cwd=Path(__file__).resolve().parents[2], timeout=120,
                              capture_output=True, text=True)
        cases = ET.parse(report).findall(".//testcase") if report.exists() else []
        return {"returncode": proc.returncode, "stdout": proc.stdout[-1500:],
                "stderr": proc.stderr[-500:], "passed": [
                    case.attrib["name"] for case in cases
                    if not any(c.tag in {"error", "failure", "skipped"} for c in case)
                ]}


def probes_valid(record: dict[str, Any]) -> bool:
    return record.get("returncode") == 0 and sorted(record.get("passed", [])) == sorted(
        node.split("::")[1] for node in PROBES
    )


def repair(repo: Path, sites: tuple[tuple[str, int], ...], old: bytes, new: bytes) -> None:
    from .gate_adapters import _write_modified

    for file, line in sites:
        path = repo / file
        lines = path.read_bytes().splitlines(keepends=True)
        if len(lines) < line or lines[line - 1].count(old) != 1:
            raise ValueError(f"Unexpected call at {file}:{line}")
        lines[line - 1] = lines[line - 1].replace(old, new)
        _write_modified(repo, path, b"".join(lines))


def measured(record: dict[str, Any]) -> bool:
    payload = record.get("payload", {}).get("result")
    return (record.get("status") == "PASS" and record.get("returncode") == 0
            and isinstance(payload, dict) and isinstance(payload.get("findings"), list)
            and payload.get("overall_status") in {
                "compatible", "confirmed_break", "indeterminate"})


def sites(record: dict[str, Any]) -> list[tuple[str, int]]:
    return [(x["file"], x["line"]) for x in record["payload"]["result"]["findings"]
            if x["status"] == "confirmed_break"]
