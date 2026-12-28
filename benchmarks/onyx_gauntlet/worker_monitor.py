"""External process-tree memory sampling for certification workloads."""
from __future__ import annotations

import ctypes
import os
import threading
from pathlib import Path
from typing import Any


def _windows_workers(pid: int) -> dict[int, dict[str, int]]:
    """Observe both the venv launcher and the interpreter it starts."""
    from ctypes import wintypes as w

    class Entry(ctypes.Structure):
        _fields_ = [
            ("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD),
            ("heap", ctypes.c_size_t), ("module", w.DWORD), ("threads", w.DWORD),
            ("parent", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD),
            ("name", w.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
    kernel.OpenProcess.restype = w.HANDLE
    raw = kernel.CreateToolhelp32Snapshot(2, 0)
    if raw == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    snapshot = w.HANDLE(raw)
    entry = Entry(size=ctypes.sizeof(Entry))
    workers = {pid}
    try:
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            if entry.parent == pid and entry.name.lower().startswith("python"):
                workers.add(int(entry.pid))
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    result = {}
    for worker in workers:
        handle = w.HANDLE(kernel.OpenProcess(0x0410, False, worker))
        if not handle:
            continue
        try:
            class Counters(ctypes.Structure):
                _fields_ = [
                    ("cb", w.DWORD), ("page_fault_count", w.DWORD),
                    ("peak_working_set_size", ctypes.c_size_t),
                    ("working_set_size", ctypes.c_size_t),
                    ("quota_peak_paged_pool_usage", ctypes.c_size_t),
                    ("quota_paged_pool_usage", ctypes.c_size_t),
                    ("quota_peak_non_paged_pool_usage", ctypes.c_size_t),
                    ("quota_non_paged_pool_usage", ctypes.c_size_t),
                    ("pagefile_usage", ctypes.c_size_t),
                    ("peak_pagefile_usage", ctypes.c_size_t),
                ]
            counts = Counters()
            counts.cb = ctypes.sizeof(counts)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counts), counts.cb):
                result[worker] = {
                    "working_set": int(counts.working_set_size),
                    "peak_working_set": int(counts.peak_working_set_size),
                    "private": int(counts.pagefile_usage),
                    "peak_private": int(counts.peak_pagefile_usage),
                    "page_faults": int(counts.page_fault_count),
                }
        finally:
            kernel.CloseHandle(handle)
    return result


def _peaks(pid: int) -> dict[int, dict[str, int]]:
    if os.name == "nt":
        return _windows_workers(pid)
    path = Path("/proc") / str(pid) / "status"
    if path.exists():
        for line in path.read_text().splitlines():
            if line.startswith("VmHWM:"):
                return {pid: {"peak_working_set": int(line.split()[1]) * 1024}}
    return {}


class WorkerMonitor:
    """Record kernel high-water marks without changing the analysis process."""

    def __init__(self, pid: int, repo: Path, *, storage: bool = False) -> None:
        self.pid = pid
        self.directory = repo / ".blastradius" if storage else None
        self.done = threading.Event()
        self.peaks: dict[int, dict[str, int]] = {}
        self.initial_page_faults: dict[int, int] = {}
        self.storage_peak = 0
        self.errors: list[str] = []
        self.samples = 0
        self.minimum_ram: float | None = None
        self.worker = threading.Thread(target=self._run, daemon=True)
        self.worker.start()

    def _run(self) -> None:
        from .measurements import available_ram_mib

        while not self.done.is_set():
            try:
                for pid, current in _peaks(self.pid).items():
                    prior = self.peaks.setdefault(pid, {})
                    self.initial_page_faults.setdefault(pid, current.get("page_faults", 0))
                    for key, value in current.items():
                        prior[key] = max(prior.get(key, 0), value)
                available = available_ram_mib()
                if available is not None:
                    self.minimum_ram = (
                        available if self.minimum_ram is None else min(self.minimum_ram, available)
                    )
                if self.directory is not None:
                    self.storage_peak = max(self.storage_peak, self._size())
                self.samples += 1
            except (OSError, ValueError) as exc:
                if len(self.errors) < 5:
                    self.errors.append(str(exc))
            self.done.wait(0.25)

    def _size(self) -> int:
        if not self.directory:
            return 0
        total = 0
        for path in self.directory.rglob("*"):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except FileNotFoundError:
                continue
        return total

    def finish(self) -> dict[str, Any]:
        self.done.set()
        self.worker.join(timeout=2)
        if self.worker.is_alive():
            self.errors.append("worker monitoring failed to stop")
        result = {
            "pid": self.pid,
            "peak_by_pid": {
                pid: item.get("peak_working_set", 0)
                for pid, item in self.peaks.items()
            },
            "memory_by_pid": self.peaks,
            "peak_working_set_bytes": max(
                (item.get("peak_working_set", 0) for item in self.peaks.values()),
                default=None,
            ),
            "peak_private_bytes": max(
                (item.get("peak_private", 0) for item in self.peaks.values()),
                default=None,
            ),
            "page_fault_delta": sum(
                item.get("page_faults", 0) - self.initial_page_faults.get(pid, 0)
                for pid, item in self.peaks.items()
            ),
            "available_ram_min_mib": self.minimum_ram,
            "samples": self.samples, "errors": self.errors,
        }
        if self.directory:
            settled = self._size()
            result.update(
                settled_bytes=settled, sampled_peak_bytes=max(settled, self.storage_peak)
            )
        return result
