"""Load canonical skill resources from the installed BlastRadius package."""

from __future__ import annotations

from importlib import resources as importlib_resources
from typing import Any, Final

RESOURCE_PACKAGE: Final = "blastradius.resources"
SKILL_FILE: Final = "SKILL.md"
REFERENCE_FILES: Final[tuple[str, ...]] = (
    "references/limitations.md",
    "references/output-schema.md",
)
SKILL_FILES: Final[tuple[str, ...]] = (SKILL_FILE, *REFERENCE_FILES)

MARKER_START: Final = "<!-- blastradius:start -->"
MARKER_END: Final = "<!-- blastradius:end -->"
ROUTING_RULE: Final = (
    f"{MARKER_START} Use BlastRadius when a change crosses a route, schema, service, or "
    "import boundary, or when one focused search leaves callers unclear. For an obvious edit, "
    "use native search and batch editing. Verify with BlastRadius when a contract, edit "
    f"scope, or checker scope remains unresolved. {MARKER_END}"
)


def _traversable(name: str) -> Any:
    if not name or name.startswith("/") or ".." in name.split("/"):
        raise ValueError(f"invalid packaged resource name: {name!r}")
    node = importlib_resources.files(RESOURCE_PACKAGE)
    for part in name.split("/"):
        node = node.joinpath(part)
    if not node.is_file():
        raise FileNotFoundError(f"packaged resource is missing: {name}")
    return node


def read_resource(name: str) -> str:
    """Read one packaged UTF-8 resource by POSIX relative name."""
    return str(_traversable(name).read_text(encoding="utf-8"))


def load_skill_text() -> str:
    """Return the canonical packaged ``SKILL.md`` text."""
    return read_resource(SKILL_FILE)


def load_reference(name: str) -> str:
    """Return a packaged reference document by file name or relative path."""
    normalized = name if "/" in name else f"references/{name}"
    if normalized not in REFERENCE_FILES:
        raise ValueError(f"unknown BlastRadius reference: {name}")
    return read_resource(normalized)


def skill_files() -> dict[str, str]:
    """Return every packaged skill file keyed by its skill-relative POSIX path."""
    return {name: read_resource(name) for name in SKILL_FILES}


def resource_report() -> dict[str, bool]:
    """Return a deterministic availability report for doctor output."""
    report: dict[str, bool] = {}
    for name in SKILL_FILES:
        try:
            report[name] = bool(read_resource(name).strip())
        except (OSError, UnicodeError, ValueError, FileNotFoundError):
            report[name] = False
    return report


def missing_resources() -> list[str]:
    """Return packaged skill resources that are absent or empty."""
    return [name for name, present in resource_report().items() if not present]
