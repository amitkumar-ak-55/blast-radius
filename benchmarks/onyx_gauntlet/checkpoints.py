"""Atomic checkpoint and report persistence for the release gauntlet."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"malformed checkpoint: {path}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"checkpoint must contain an object: {path}")
    return value


def markdown_report(result: dict[str, Any]) -> str:
    lines = [
        "# BlastRadius Onyx gauntlet",
        "",
        f"Status: {result.get('status', 'UNKNOWN')}",
        "",
        "| Gate | Status | Wall seconds |",
        "|---:|---|---:|",
    ]
    for gate_id, gate in sorted(result.get("gates", {}).items(), key=lambda item: int(item[0])):
        lines.append(
            f"| {gate_id} | {gate.get('status', 'NOT_MEASURED')} | {gate.get('wall_s', '')} |"
        )
    return "\n".join(lines) + "\n"
