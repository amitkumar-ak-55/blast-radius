"""Reproducible generated-repository scale and compressed-cache measurement."""
from __future__ import annotations

import argparse
import cProfile
import json
import platform
import pstats
import tempfile
from pathlib import Path
from time import perf_counter

from blastradius import snapshot_service as snapshots
from blastradius.resolver import resolve_references


def run(files: int) -> dict[str, object]:
    """Measure one cold and disk-warm snapshot on a temporary mixed-language repo."""
    with tempfile.TemporaryDirectory(prefix="br-scale-") as directory:
        root = Path(directory)
        for number in range(files):
            package = root / f"package{number // 2}"
            package.mkdir(exist_ok=True)
            if number % 2:
                text = "".join(f"export function {name}() {{ return 1; }}\n"
                               for name in ("get", "id", "config", "logger", "types"))
                text += "export function run(obj: any) { return obj.get(); }\n"
                (package / "frontend.ts").write_text(text, encoding="utf-8")
            else:
                text = "".join(f"def {name}():\n    return 1\n"
                               for name in ("get", "id", "config", "logger", "types"))
                text += "def run(obj):\n    return obj.get()\n"
                (package / "backend.py").write_text(text, encoding="utf-8")
        profile = cProfile.Profile()
        start = perf_counter()
        cold, _, _ = snapshots.ensure_graph_state(root)
        cold_seconds = perf_counter() - start
        profile.enable()
        resolve_references(cold._file_facts, root)
        profile.disable()
        stats = pstats.Stats(profile)
        hotspots = sorted(stats.stats.items(), key=lambda item: -item[1][3])[:12]
        snapshots._graph_cache.clear()
        snapshots._disk_entries_cache.clear()
        start = perf_counter()
        warm, _, _ = snapshots.ensure_graph_state(root)
        warm_seconds = perf_counter() - start
        assert cold.get_callers("package0.backend.get") == warm.get_callers("package0.backend.get")
        return {
            "repo": "generated mixed Python/TypeScript monorepo",
            "task_count": 1, "run_count": 1, "files": files,
            "platform": platform.system(),
            "cold_seconds": cold_seconds, "disk_warm_seconds": warm_seconds,
            "stored_resolution_edges": len(cold.resolution.edges),
            "stored_graph_edges": cold.edge_count,
            "candidate_targets": sum(map(len, cold.resolution.candidate_targets.values())),
            "logical_candidate_edges": sum(
                len(cold.resolution.candidate_targets[edge.candidate_group])
                for edge in cold.resolution.edges if edge.candidate_group
            ),
            "cache_bytes": (root / ".blastradius" / "cache.bin").stat().st_size,
            "resolved_cache_bytes": (root / ".blastradius" / "resolved.bin").stat().st_size,
            "cold_warm_callers_equal": True,
            "hotspots": [
                {"function": f"{Path(key[0]).name}:{key[1]}:{key[2]}",
                 "calls": value[1], "cumulative_seconds": value[3]}
                for key, value in hotspots
            ],
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=8884)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = run(args.files)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))
