"""Continuous cache-footprint monitoring for the six Gate 7 checkpoints."""

from __future__ import annotations

import sqlite3
import contextlib
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .measurements import available_ram_mib, storage_snapshot


class StorageMonitor:
    """Sample an owned cache directory until the lifecycle is fully complete."""

    def __init__(self, repo: Path, interval_s: float = 0.05) -> None:
        self.repo = repo
        self.interval_s = interval_s
        self.samples: list[tuple[float, int]] = []
        self.sample_records: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.errors: list[str] = []
        self._thread: threading.Thread | None = None

    def __enter__(self) -> StorageMonitor:
        self._record_sample()
        self._thread = threading.Thread(target=self._sample, name="br-storage-monitor")
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._record_sample()
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                raise RuntimeError("storage sampler did not stop")
        self._record_sample()

    def _sample(self) -> None:
        while not self._stop.is_set():
            self._record_sample()
            self._stop.wait(self.interval_s)

    def summary(self) -> dict[str, Any]:
        totals = [value for _, value in self.samples]
        times = [value for value, _ in self.samples]
        intervals = [
            later - earlier for earlier, later in zip(times, times[1:], strict=False)
        ]
        excessive = [gap for gap in intervals if gap > self.interval_s * 3]
        component_peaks: dict[str, int] = {}
        for record in self.sample_records:
            for key, value in record.items():
                if key != "monotonic":
                    component_peaks[key] = max(component_peaks.get(key, 0), int(value))
        return {
            "peak_total_bytes": max(totals, default=0),
            "sampling_interval_s": self.interval_s,
            "sampling_gaps": len(excessive),
            "largest_sampling_gap_s": max(intervals, default=0.0),
            "excessive_sampling_gaps": len(excessive),
            "sample_count": len(self.samples),
            "component_peaks": component_peaks,
        }

    def _record_sample(self) -> dict[str, int]:
        with self._lock:
            now = time.monotonic()
            try:
                values = _component_bytes(self.repo / ".blastradius")
            except OSError as exc:
                self.errors.append(str(exc))
                return {}
            self.samples.append((now, values["total_bytes"]))
            self.sample_records.append({"monotonic": now, **values})
            return values


def _component_bytes(root: Path) -> dict[str, int]:
    values = {"total_bytes": 0, "sqlite_bytes": 0, "wal_bytes": 0,
              "shm_bytes": 0, "journal_bytes": 0, "temporary_bytes": 0,
              "session_bytes": 0, "other_bytes": 0}
    def scan_error(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):
            raise exc

    paths = (Path(folder) / name for folder, _, files in os.walk(root, onerror=scan_error)
             for name in files)
    for path in paths:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            continue
        name = path.name
        values["total_bytes"] += size
        if name == "cache.sqlite":
            key = "sqlite_bytes"
        elif name.endswith("-wal"):
            key = "wal_bytes"
        elif name.endswith("-shm"):
            key = "shm_bytes"
        elif name.endswith("-journal"):
            key = "journal_bytes"
        elif name.startswith(("session-", "session_")):
            key = "session_bytes"
        elif name.endswith((".tmp", ".part")):
            key = "temporary_bytes"
        else:
            key = "other_bytes"
        values[key] += size
    return values


def checkpoint(repo: Path, label: str, monitor: StorageMonitor) -> dict[str, Any]:
    components = monitor._record_sample()
    value = storage_snapshot(repo, label)
    value.update(components)
    value.update(monitor.summary())
    value["available_ram_mib"] = available_ram_mib()
    value["peak_total_mib"] = round(value["peak_total_bytes"] / 1048576, 4)
    return value


def run_lifecycle(
    repo: Path, operations: list[tuple[str, Callable[[], None]]],
    *, sessions: Callable[[Callable[[], None]], None] | None = None,
) -> dict[str, Any]:
    """Run all lifecycle operations under one monitor and return six checkpoints."""
    if _component_bytes(repo / ".blastradius")["total_bytes"]:
        raise ValueError("Gate 7 requires an empty application cache before cold build")
    checkpoints: list[dict[str, Any]] = []
    active: list[dict[str, Any]] = []
    with StorageMonitor(repo) as monitor:
        for label, operation in operations:
            operation()
            checkpoints.append(checkpoint(repo, label, monitor))
        if sessions is not None:
            def record_active() -> None:
                active.append(checkpoint(repo, "mcp_sessions", monitor))
            sessions(record_active)
            if active:
                checkpoints.append(active[-1])
    final = checkpoint(repo, "final_shutdown", monitor)
    checkpoints.append(final)
    peak = max((item["peak_total_bytes"] for item in checkpoints), default=0)
    settled = max((item["settled_total_bytes"] for item in checkpoints), default=0)
    db = repo / ".blastradius" / "cache.sqlite"
    page_size = page_count = freelist = None
    if db.exists():
        uri = f"{db.resolve().as_uri()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
            page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
            page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
            freelist = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
    return {
        "checkpoints": checkpoints,
        "active_samples": active,
        "sampling_errors": monitor.errors,
        "checkpoint_count": len(checkpoints),
        "peak_total_bytes": peak,
        "settled_total_bytes": settled,
        "peak_total_mib": round(peak / 1048576, 4),
        "settled_total_mib": round(settled / 1048576, 4),
        "page_size": page_size,
        "page_count": page_count,
        "freelist": freelist,
        "continuous_monitor": True,
        "sampling_gaps": max((item["sampling_gaps"] for item in checkpoints), default=0),
        "largest_sampling_gap_s": max(
            (item["largest_sampling_gap_s"] for item in checkpoints), default=0.0
        ),
    }
