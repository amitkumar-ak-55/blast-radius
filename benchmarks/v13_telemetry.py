"""Typed telemetry schema and paired-trial summary math for v1.3 validation."""

from __future__ import annotations

import statistics
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

MetricValue = int | float | Literal["unavailable"]
CacheState = Literal["cold", "warm"]
CertificationStatus = Literal["pilot", "release_candidate"]


def _is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


@dataclass(frozen=True)
class RunProvenance:
    """Immutable provenance for a single trial run."""

    repo_commit: str
    execution_root: str
    app_root: str
    blastradius_version: str
    arm: str
    mcp_profile: str
    output_profile: str
    cache_state: CacheState
    fixture_source: str = "unavailable"


@dataclass(frozen=True)
class UsageMetrics:
    """Host-reported usage metrics; unexposed values MUST remain 'unavailable'."""

    wall_time_s: MetricValue = "unavailable"
    time_to_first_edit_ms: MetricValue = "unavailable"
    model_requests: MetricValue = "unavailable"
    read_search_calls: MetricValue = "unavailable"
    edit_calls: MetricValue = "unavailable"
    mcp_calls: MetricValue = "unavailable"
    cached_input_tokens: MetricValue = "unavailable"
    uncached_input_tokens: MetricValue = "unavailable"
    output_tokens: MetricValue = "unavailable"
    estimated_cost_usd: MetricValue = "unavailable"
    model_visible_bytes: MetricValue = "unavailable"


@dataclass(frozen=True)
class VerificationRecord:
    """Strict separation between agent-chosen checks and independent grader checks."""

    agent_checks: list[dict[str, Any]] = field(default_factory=list)
    grader_checks: list[dict[str, Any]] = field(default_factory=list)
    stray_generated_files: list[str] = field(default_factory=list)
    independently_correct: bool = False


@dataclass(frozen=True)
class TrialTelemetry:
    """Complete telemetry record for one trial of one task under one arm."""

    task_id: str
    pair_index: int
    provenance: RunProvenance
    usage: UsageMetrics
    verification: VerificationRecord

    def to_dict(self) -> dict[str, Any]:
        """Serialize to deterministic dictionary preserving 'unavailable' literals."""
        return asdict(self)


@dataclass(frozen=True)
class PairedArmSummary:
    """Paired comparison summary between arm A and arm B."""

    arm_a: str
    arm_b: str
    pair_count: int
    certification_status: CertificationStatus
    pass_rate_a: MetricValue
    pass_rate_b: MetricValue
    median_wall_time_delta_pct: MetricValue
    median_uncached_input_delta_pct: MetricValue
    cached_input_reported: bool
    output_tokens_reported: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize summary to dictionary."""
        return asdict(self)


def _paired_delta_pct(a_val: MetricValue, b_val: MetricValue) -> float | None:
    if not (_is_num(a_val) and _is_num(b_val)):
        return None
    a_f, b_f = float(a_val), float(b_val)
    if a_f <= 0.0:
        return None
    return ((b_f - a_f) / a_f) * 100.0


def _index_arm_trials(
    arm: str, trials: list[TrialTelemetry]
) -> dict[tuple[str, int], TrialTelemetry]:
    indexed: dict[tuple[str, int], TrialTelemetry] = {}
    for t in trials:
        if t.provenance.arm != arm:
            raise ValueError(
                f"Expected arm {arm!r} in ({t.task_id}, {t.pair_index}), "
                f"got {t.provenance.arm!r}"
            )
        key = (t.task_id, t.pair_index)
        if key in indexed:
            raise ValueError(f"Duplicate trial key {key!r} for arm {arm!r}")
        indexed[key] = t
    return indexed


def compute_paired_summary(
    arm_a: str,
    arm_b: str,
    trials_a: list[TrialTelemetry],
    trials_b: list[TrialTelemetry],
) -> PairedArmSummary:
    """Compute paired-trial deltas and pilot vs release_candidate status."""
    by_pair_a = _index_arm_trials(arm_a, trials_a)
    by_pair_b = _index_arm_trials(arm_b, trials_b)
    common_keys = sorted(set(by_pair_a) & set(by_pair_b))
    pair_count = len(common_keys)
    cert: CertificationStatus = "pilot" if pair_count < 10 else "release_candidate"

    if pair_count == 0:
        return PairedArmSummary(
            arm_a=arm_a,
            arm_b=arm_b,
            pair_count=0,
            certification_status=cert,
            pass_rate_a="unavailable",
            pass_rate_b="unavailable",
            median_wall_time_delta_pct="unavailable",
            median_uncached_input_delta_pct="unavailable",
            cached_input_reported=False,
            output_tokens_reported=False,
        )

    paired_a = [by_pair_a[k] for k in common_keys]
    paired_b = [by_pair_b[k] for k in common_keys]
    pass_a = round(
        sum(1 for t in paired_a if t.verification.independently_correct) / pair_count, 4
    )
    pass_b = round(
        sum(1 for t in paired_b if t.verification.independently_correct) / pair_count, 4
    )

    wall_deltas = [
        d
        for ta, tb in zip(paired_a, paired_b, strict=True)
        if (d := _paired_delta_pct(ta.usage.wall_time_s, tb.usage.wall_time_s)) is not None
    ]
    uncached_deltas = [
        d
        for ta, tb in zip(paired_a, paired_b, strict=True)
        if (
            d := _paired_delta_pct(ta.usage.uncached_input_tokens, tb.usage.uncached_input_tokens)
        )
        is not None
    ]

    med_wall: MetricValue = (
        round(float(statistics.median(wall_deltas)), 2)
        if len(wall_deltas) == pair_count
        else "unavailable"
    )
    med_uncached: MetricValue = (
        round(float(statistics.median(uncached_deltas)), 2)
        if len(uncached_deltas) == pair_count
        else "unavailable"
    )
    cached_ok = all(
        _is_num(t.usage.cached_input_tokens) for t in (*paired_a, *paired_b)
    )
    out_ok = all(_is_num(t.usage.output_tokens) for t in (*paired_a, *paired_b))

    return PairedArmSummary(
        arm_a=arm_a,
        arm_b=arm_b,
        pair_count=pair_count,
        certification_status=cert,
        pass_rate_a=pass_a,
        pass_rate_b=pass_b,
        median_wall_time_delta_pct=med_wall,
        median_uncached_input_delta_pct=med_uncached,
        cached_input_reported=cached_ok,
        output_tokens_reported=out_ok,
    )
