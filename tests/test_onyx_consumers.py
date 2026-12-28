"""Full consumer recall must survive checkpoint serialization."""
import json

from benchmarks.onyx_gauntlet.gate_slice import pinned_sites
from benchmarks.onyx_gauntlet.runner import _validate_gate_record


def test_gate9_requires_every_external_site_and_only_one_local_call() -> None:
    sites = pinned_sites()
    assert ("backend/ee/onyx/external_permissions/canvas/group_sync.py", 85) in sites
    assert ("backend/onyx/utils/retry_after.py", 49) in sites
    producer = "backend/onyx/utils/datetime.py"
    findings = [
        dict(file=file, line=line, kind="python_signature", status="confirmed_break",
             reason="missing required argument 'tz_name'",
             evidence=dict(producer_file=producer, function="datetime_to_utc"))
        for file, line in sites + [(producer, 26)]
    ]
    result = dict(overall_status="confirmed_break", findings=findings)
    record = dict(
        gate="9", status="PASS", independent=True, inventory=sites,
        changed_files=[producer], producer_local=[(producer, 26)],
        observed=sorted(sites + [(producer, 26)]), unexpected=[(producer, 26)],
        expected_sites=55, observed_sites=55, full_repository_sites=55,
        expected_files=29, full_repository_files=29, missing=[], external_unexpected=[],
        measurement=dict(status="PASS", returncode=0, payload=dict(result=result)),
    )
    assert _validate_gate_record("9", record)["valid"]
    assert _validate_gate_record("9", json.loads(json.dumps(record)))["valid"]
    findings[0] = findings[1]
    assert not _validate_gate_record("9", record)["valid"]
    findings.pop()
    assert not _validate_gate_record("9", record)["valid"]
