"""Claude Stop hook. Check the installed project once at handoff."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any


def evaluate_hook_payload(
    payload: dict[str, Any], *, cwd: Path | None = None
) -> dict[str, Any] | None:
    """Return one actionable finding for a completed turn."""
    if payload.get("hook_event_name") != "Stop" or payload.get("stop_hook_active"):
        return None
    root = cwd or Path(__file__).resolve().parents[2]
    launcher = root / ".blastradius/runtime/launcher.py"
    if not launcher.is_file():
        return None
    proc = subprocess.run(
        [sys.executable, str(launcher), "check", "--repo", str(root), "--json"],
        cwd=root, capture_output=True, timeout=60, check=False,
    )
    if proc.returncode != 1:
        return None
    result = json.loads(proc.stdout)
    if result.get("overall_status") != "confirmed_break":
        return None
    for row in result["findings"]:
        if row["status"] == "confirmed_break":
            reason = f"{row['file']}:{row['line']} {row['kind']}: {row['reason']}"
            return {"decision": "block", "reason": reason}
    return None


def main() -> int:
    """Write Stop feedback only for a confirmed finding."""
    try:
        payload = json.load(sys.stdin)
        if isinstance(payload, dict) and (result := evaluate_hook_payload(payload)):
            sys.stdout.write(json.dumps(result) + "\n")
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
