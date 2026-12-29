"""Pre-registered task definitions, locked prompts, oracle specs, and SHA-256 lock."""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

ONYX_SHA = "a1c75742d4ce848e56b1dd95e174aff2ba31cd1e"
ONYX_REPO_URL = "https://github.com/onyx-dot-app/onyx.git"
BLASTRADIUS_VERSION = "1.3.0"
BLASTRADIUS_DIST_NAME = "blastradius-skill"
MAX_BASE_CACHE_BYTES = 52_428_800
MAX_WARM_HEAD_CHECK_S = 5.0

DEFAULT_MAX_TURNS = 25
DEFAULT_TIMEOUT_S = 600
DEFAULT_MAX_HOOK_RETRIES = 3

VALID_ARMS = ("plain", "hook", "mcp")
VALID_TASKS = ("T1", "T2", "T3")


@dataclass(frozen=True)
class OracleSite:
    """Single pinned consumer site in the Onyx repository."""

    file: str
    line: int


@dataclass(frozen=True)
class TaskSpec:
    """Immutable specification of a benchmark task."""

    task_id: str
    slug: str
    title: str
    producer_file: str
    prompt: str
    core_sites: tuple[OracleSite, ...]
    bonus_sites: tuple[OracleSite, ...]
    allowed_extra_prefixes: tuple[str, ...]


TASKS: dict[str, TaskSpec] = {
    "T1": TaskSpec(
        task_id="T1",
        slug="http-pat-prefix",
        title="HTTP PAT Router Prefix Rename",
        producer_file="backend/onyx/server/pat/api.py",
        prompt=(
            'Update the Personal Access Token (PAT) API router prefix in '
            'backend/onyx/server/pat/api.py from "/user/pats" to "/user/pats-v2", '
            "and update all callers and references across the repository so everything "
            "stays consistent. Do not add compatibility shims, duplicate/alias routers, "
            "or redirects, and do not change unrelated endpoints."
        ),
        core_sites=(
            OracleSite("web/src/views/settings/PATModal.tsx", 418),
            OracleSite("web/src/views/settings/ThirdPartyAccessSettings.tsx", 126),
        ),
        bonus_sites=(
            OracleSite("web/src/lib/app/components/AccountPopover.tsx", 298),
            OracleSite("web/src/lib/swr-keys.ts", 230),
            OracleSite("web/src/lib/swr-keys.ts", 234),
        ),
        allowed_extra_prefixes=(
            "backend/tests/",
            "web/tests/",
            "web/src/views/settings/LLMGatewaySection.tsx",
            "web/src/views/settings/PATModal.test.tsx",
        ),
    ),
    "T2": TaskSpec(
        task_id="T2",
        slug="py-fanin-sig",
        title="Python Fan-In Signature Change (restrict_in_playground)",
        producer_file="backend/onyx/server/playground.py",
        prompt=(
            "In backend/onyx/server/playground.py, update restrict_in_playground to "
            "require a keyword-only parameter `reason: str` with no default value, "
            "and update every call site across the codebase to pass an appropriate "
            "reason. Do not add a default value, *args, or **kwargs."
        ),
        core_sites=(
            OracleSite("backend/ee/onyx/server/enterprise_settings/api.py", 58),
            OracleSite("backend/ee/onyx/server/enterprise_settings/api.py", 354),
            OracleSite("backend/ee/onyx/server/features/hooks/api.py", 187),
            OracleSite("backend/ee/onyx/server/log_export/api.py", 64),
            OracleSite("backend/ee/onyx/server/manage/standard_answer.py", 33),
            OracleSite("backend/ee/onyx/server/tenants/anonymous_users_api.py", 49),
            OracleSite("backend/onyx/server/api_key/api.py", 32),
            OracleSite("backend/onyx/server/manage/embedding/api.py", 44),
            OracleSite("backend/onyx/server/manage/image_generation/api.py", 41),
            OracleSite("backend/onyx/server/manage/llm/api.py", 209),
            OracleSite("backend/onyx/server/manage/search_settings.py", 138),
            OracleSite("backend/onyx/server/manage/sso/api.py", 121),
            OracleSite("backend/tests/unit/onyx/server/test_playground_restrictions.py", 52),
            OracleSite("backend/tests/unit/onyx/server/test_playground_restrictions.py", 69),
            OracleSite("backend/tests/unit/onyx/server/test_playground_restrictions.py", 77),
            OracleSite("backend/tests/unit/onyx/server/test_playground_restrictions.py", 182),
        ),
        bonus_sites=(),
        allowed_extra_prefixes=("backend/tests/",),
    ),
    "T3": TaskSpec(
        task_id="T3",
        slug="tsx-closed-prop",
        title="TSX Closed-Interface Prop Rename (PageSelector)",
        producer_file="web/src/components/PageSelector.tsx",
        prompt=(
            "In web/src/components/PageSelector.tsx, rename the required prop "
            "onPageChange in PageSelectorProps to onSelectPage (and update "
            "PageSelector's implementation accordingly), and update all JSX consumers "
            "across the repository. Do not keep onPageChange as an optional or "
            "deprecated fallback prop."
        ),
        core_sites=(
            OracleSite("web/src/app/admin/bots/SlackBotTable.tsx", 127),
            OracleSite("web/src/app/admin/bots/[bot-id]/SlackChannelConfigsTable.tsx", 180),
            OracleSite("web/src/app/admin/documents/feedback/DocumentFeedbackTable.tsx", 166),
            OracleSite("web/src/app/admin/documents/sets/page.tsx", 354),
            OracleSite(
                "web/src/app/ee/admin/performance/query-history/QueryHistoryTable.tsx", 245
            ),
            OracleSite(
                "web/src/app/ee/admin/performance/query-history/QueryHistoryTable.tsx", 370
            ),
            OracleSite("web/src/app/ee/admin/standard-answer/page.tsx", 336),
        ),
        bonus_sites=(),
        allowed_extra_prefixes=("web/tests/",),
    ),
}


SCHEDULES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "A": (("T1", "T2", "T3"), ("plain", "hook")),
    "B": (("T1", "T2"), ("plain", "hook", "mcp")),
    "full": (("T1", "T2", "T3"), ("plain", "hook", "mcp")),
}


def expand_schedule(
    schedule: str,
    tasks_override: list[str] | None = None,
    arms_override: list[str] | None = None,
) -> list[tuple[str, str]]:
    """Expand a schedule name and optional overrides into ordered (task_id, arm) pairs."""
    if schedule not in SCHEDULES:
        raise ValueError(f"Unknown schedule {schedule!r}; expected one of {sorted(SCHEDULES)}")
    default_tasks, default_arms = SCHEDULES[schedule]
    tasks = tuple(tasks_override) if tasks_override else default_tasks
    arms = tuple(arms_override) if arms_override else default_arms
    for task_id in tasks:
        if task_id not in TASKS:
            raise ValueError(f"Unknown task {task_id!r}; expected one of {VALID_TASKS}")
    for arm in arms:
        if arm not in VALID_ARMS:
            raise ValueError(f"Unknown arm {arm!r}; expected one of {VALID_ARMS}")
    return [(task_id, arm) for task_id in tasks for arm in arms]


def build_manifest_payload(
    *,
    schedule: str,
    runs: list[tuple[str, str]],
    agent: str,
    model: str,
    max_turns: int,
    timeout_s: int,
    max_hook_retries: int,
    wheel_info: dict[str, Any],
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """Construct the pre-registration manifest payload and compute its SHA-256 lock."""
    core_payload = {
        "onyx_sha": ONYX_SHA,
        "blastradius_version": BLASTRADIUS_VERSION,
        "tasks": {
            tid: {
                "slug": spec.slug,
                "title": spec.title,
                "producer_file": spec.producer_file,
            }
            for tid, spec in sorted(TASKS.items())
        },
        "prompts": {tid: spec.prompt for tid, spec in sorted(TASKS.items())},
        "oracle_inventories": {
            tid: {
                "core_sites": [asdict(s) for s in spec.core_sites],
                "bonus_sites": [asdict(s) for s in spec.bonus_sites],
            }
            for tid, spec in sorted(TASKS.items())
        },
        "schedules": {
            "selected": schedule,
            "runs": [{"task_id": t, "arm": a} for t, a in runs],
        },
        "caps": {
            "agent": agent,
            "model": model,
            "reasoning_effort": reasoning_effort,
            "max_turns": max_turns,
            "timeout_s": timeout_s,
            "max_hook_retries": max_hook_retries,
        },
    }
    canonical = json.dumps(core_payload, sort_keys=True, separators=(",", ":"))
    manifest_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        **core_payload,
        "manifest_sha256": manifest_sha256,
        "harness_git_sha": _current_git_sha(),
        "pilot_wheel": wheel_info,
    }


def _current_git_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(Path(__file__).resolve().parents[2]), "rev-parse", "HEAD"],
            text=True,
            encoding="utf-8",
            timeout=10,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def write_manifest(out_dir: Path, payload: dict[str, Any]) -> Path:
    """Write manifest.json deterministically before Run 1 starts."""
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "manifest.json"
    target.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return target
