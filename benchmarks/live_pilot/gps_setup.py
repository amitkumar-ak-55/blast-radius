"""GPS arm workspace and Codex developer_instructions helpers (zero git churn)."""

from __future__ import annotations

import json
from pathlib import Path

from blastradius.setup.resources import (  # type: ignore[import-untyped]
    MARKER_END,
    MARKER_START,
    ROUTING_RULE,
    load_skill_text,
)


def _git_exclude_agents(run_dir: Path) -> None:
    exclude_file = run_dir / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8") if exclude_file.is_file() else ""
    if ".agents/" not in existing:
        sep = "\n" if existing and not existing.endswith("\n") else ""
        exclude_file.write_text(existing + sep + ".agents/\n", encoding="utf-8")


def setup_codex_gps_workspace(run_dir: Path) -> str:
    """Install repo-local Codex skill into ``.git/info/exclude`` and return GPS instructions."""
    _git_exclude_agents(run_dir)
    skill_path = run_dir / ".agents" / "skills" / "blastradius" / "SKILL.md"
    skill_path.parent.mkdir(parents=True, exist_ok=True)
    skill_path.write_text(load_skill_text(), encoding="utf-8")
    clean_rule = ROUTING_RULE.replace(MARKER_START, "").replace(MARKER_END, "").strip()
    return (
        f"{clean_rule} "
        "Workflow: (1) Before running rg/grep or reading files for any shared symbol, schema, "
        "or HTTP route, call get_blast_radius(symbol=..., view='plan'). "
        "(2) Follow plan.edit_order and trust plan.scan_summary: when blind_spots is 0, skip rg "
        "for indexed code callers (.py/.ts/.tsx/.js/.jsx/.prisma). "
        "(3) Do NOT call verify_edit_impact because BlastRadius's Stop hook checks contracts "
        "automatically at handoff."
    )


def codex_gps_flags(
    run_dir: Path, pilot_python: Path, *, trace_path: Path | None = None
) -> list[str]:
    """Return Codex ``-c`` flags wiring Core+Compact MCP and GPS developer instructions."""
    dev_inst = setup_codex_gps_workspace(run_dir)
    root_posix = str(run_dir).replace(chr(92), "/")
    py_posix = str(pilot_python).replace(chr(92), "/")
    flags = [
        "-c", f'mcp_servers.blastradius.command="{py_posix}"',
        "-c", 'mcp_servers.blastradius.args=["-m","blastradius","serve",'
        '"--profile","core","--output-profile","compact"]',
        "-c", f'mcp_servers.blastradius.env.BLASTRADIUS_REPO_ROOT="{root_posix}"',
        "-c", "mcp_servers.blastradius.tool_timeout_sec=90",
        "-c", f"developer_instructions={json.dumps(dev_inst)}",
    ]
    if trace_path is not None:
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        tr_posix = str(trace_path).replace(chr(92), "/")
        flags.extend([
            "-c", f'mcp_servers.blastradius.env.BLASTRADIUS_MCP_TRACE_PATH="{tr_posix}"',
        ])
    return flags
