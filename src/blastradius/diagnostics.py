"""Opt-in low-overhead diagnostics for bounded benchmark subprocesses."""

from __future__ import annotations

import atexit
import ctypes
import faulthandler
import json
import os
import sys
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, cast


_DIAGNOSTIC_STATE: dict[str, Any] = {}


def _memory_sample() -> dict[str, float | None]:
    if sys.platform != "win32":
        return {
            "available_ram_mib": None,
            "working_set_mib": None,
            "private_mib": None,
            "peak_private_mib": None,
            "page_fault_count": None,
        }

    class _MemoryStatus(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                    ("total", ctypes.c_ulonglong), ("available", ctypes.c_ulonglong),
                    ("page_total", ctypes.c_ulonglong), ("page_available", ctypes.c_ulonglong),
                    ("virtual_total", ctypes.c_ulonglong),
                    ("virtual_available", ctypes.c_ulonglong), ("extended", ctypes.c_ulonglong)]

    status = _MemoryStatus()
    status.length = ctypes.sizeof(status)
    available: float | None = None
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        available = round(status.available / 1048576, 2)

    class _Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("page_fault_count", ctypes.c_ulong),
                    ("peak_working_set_size", ctypes.c_size_t),
                    ("working_set_size", ctypes.c_size_t),
                    ("quota_peak_paged_pool_usage", ctypes.c_size_t),
                    ("quota_paged_pool_usage", ctypes.c_size_t),
                    ("quota_peak_non_paged_pool_usage", ctypes.c_size_t),
                    ("quota_non_paged_pool_usage", ctypes.c_size_t),
                    ("pagefile_usage", ctypes.c_size_t), ("peak_pagefile_usage", ctypes.c_size_t)]

    counters = _Counters()
    counters.cb = ctypes.sizeof(counters)
    process = ctypes.windll.kernel32.GetCurrentProcess()
    working_set: float | None = None
    private: float | None = None
    peak_private: float | None = None
    page_faults: int | None = None
    if ctypes.windll.psapi.GetProcessMemoryInfo(
        process, ctypes.byref(counters), counters.cb
    ):
        working_set = round(counters.working_set_size / 1048576, 2)
        private = round(counters.pagefile_usage / 1048576, 2)
        peak_private = round(counters.peak_pagefile_usage / 1048576, 2)
        page_faults = int(counters.page_fault_count)
    return {
        "available_ram_mib": available,
        "working_set_mib": working_set,
        "private_mib": private,
        "peak_private_mib": peak_private,
        "page_fault_count": page_faults,
    }


def start_child_diagnostics(directory: str | Path) -> None:
    """Start opt-in stack, resource, and SQLite sampling for this process."""
    if _DIAGNOSTIC_STATE or not os.environ.get("BLASTRADIUS_DIAGNOSTIC_DIR"):
        return
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    stacks = (root / f"stacks_{os.getpid()}.log").open("a", encoding="utf-8")
    samples = root / f"process_{os.getpid()}.jsonl"
    sql_counts = {"statements": 0, "transactions": 0, "lock_statements": 0}
    real_connect: Any = sqlite3.connect

    def trace(statement: str) -> None:
        sql_counts["statements"] += 1
        upper = statement.lstrip().upper()
        if upper.startswith(("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE")):
            sql_counts["transactions"] += 1
        if "LOCK" in upper or upper.startswith("PRAGMA BUSY"):
            sql_counts["lock_statements"] += 1

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = cast(sqlite3.Connection, real_connect(*args, **kwargs))
        connection.set_trace_callback(trace)
        return connection

    cast(Any, sqlite3).connect = connect
    started = time.perf_counter()
    stop = threading.Event()

    def sample() -> None:
        while not stop.wait(5):
            record = {
                "wall_s": round(time.perf_counter() - started, 4),
                "cpu_s": round(time.process_time(), 4),
                **_memory_sample(),
                "sqlite": dict(sql_counts),
            }
            with samples.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, sort_keys=True) + "\n")
                handle.flush()

    thread = threading.Thread(target=sample, name="blastradius-diagnostic", daemon=True)
    thread.start()
    faulthandler.dump_traceback_later(5, repeat=True, file=stacks)
    initial = _memory_sample()
    _DIAGNOSTIC_STATE.update({"stop": stop, "thread": thread, "stacks": stacks,
                              "samples": samples, "started": started, "sql": sql_counts,
                              "initial_page_fault_count": initial.get("page_fault_count")})

    def finish() -> None:
        faulthandler.cancel_dump_traceback_later()
        stop.set()
        thread.join(timeout=1)
        record = {
            "event": "exit", "wall_s": round(time.perf_counter() - started, 4),
            "cpu_s": round(time.process_time(), 4), **_memory_sample(),
            "sqlite": dict(sql_counts),
        }
        initial_faults = _DIAGNOSTIC_STATE.get("initial_page_fault_count")
        current_faults = record.get("page_fault_count")
        if isinstance(initial_faults, int) and isinstance(current_faults, int):
            record["page_fault_delta"] = current_faults - initial_faults
        with samples.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
            handle.flush()
        stacks.close()

    atexit.register(finish)
