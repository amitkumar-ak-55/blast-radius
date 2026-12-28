"""Run the permanent pinned Onyx release verification gauntlet."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from onyx_gauntlet.runner import GauntletConfig, run_gauntlet


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--gates", help="comma-separated gate numbers")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--rerun-failed", action="store_true")
    parser.add_argument(
        "--workspace",
        type=Path,
        default=Path(os.environ.get("TEMP", ".")) / "br_v13_release_work" / "onyx",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(os.environ.get("TEMP", ".")) / "br_v13_release_work" / "gauntlet",
    )
    parser.add_argument(
        "--onyx-source",
        type=Path,
        default=Path(os.environ.get("TEMP", ".")) / "br_v13_rc_fix" / "onyx",
    )
    parser.add_argument(
        "--historical-object-repo",
        type=Path,
        help="verified external Git object store for Gate 12 historical replay",
    )
    return parser


def main() -> int:
    args = _parser().parse_args()
    if args.historical_object_repo is not None:
        os.environ["BLASTRADIUS_HISTORICAL_OBJECT_REPO"] = str(
            args.historical_object_repo.resolve()
        )
    if args.gates is not None and not args.gates.strip():
        raise SystemExit("--gates must contain at least one gate number")
    selected = (
        tuple(str(i) for i in range(1, 18))
        if args.all or args.gates is None
        else tuple(item.strip() for item in args.gates.split(",") if item.strip())
    )
    if any(g not in {str(i) for i in range(1, 18)} for g in selected):
        raise SystemExit("gate numbers must be between 1 and 17")
    config = GauntletConfig(
        args.workspace,
        args.output_dir,
        args.onyx_source,
        selected,
        args.resume,
        args.rerun_failed,
        args.dry_run,
    )
    result = run_gauntlet(config)
    print(
        json.dumps(
            {
                "status": result["status"],
                "gates": {k: v.get("status") for k, v in result["gates"].items()},
            },
            sort_keys=True,
        )
    )
    return (
        0
        if result["status"] in {"PASS", "INCOMPLETE"} and args.dry_run
        else (0 if result["status"] == "PASS" else 1)
    )


if __name__ == "__main__":
    sys.exit(main())
