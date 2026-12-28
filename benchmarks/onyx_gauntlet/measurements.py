"""Process and cache measurements used by the Onyx gauntlet."""

from __future__ import annotations

import ctypes
import contextlib
import json
import os
import signal
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any


def available_ram_mib() -> float | None:
    if os.name != "nt":
        return None

    class _MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("length", ctypes.c_ulong),
            ("load", ctypes.c_ulong),
            ("total", ctypes.c_ulonglong),
            ("available", ctypes.c_ulonglong),
            ("page_total", ctypes.c_ulonglong),
            ("page_available", ctypes.c_ulonglong),
            ("virtual_total", ctypes.c_ulonglong),
            ("virtual_available", ctypes.c_ulonglong),
            ("extended", ctypes.c_ulonglong),
        ]

    status = _MemoryStatus()
    status.length = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return round(status.available / (1024 * 1024), 2)


def storage_snapshot(repo: Path, label: str) -> dict[str, Any]:
    root = repo / ".blastradius"
    files = [p for p in root.rglob("*") if p.is_file()] if root.exists() else []
    total = sum(p.stat().st_size for p in files)
    result: dict[str, Any] = {
        "label": label,
        "total_bytes": total,
        "total_mib": round(total / 1048576, 4),
        "peak_total_bytes": total,
        "settled_total_bytes": total,
        "sampling_interval_s": None,
        "sampling_gaps": 0,
        "session_files": sorted(
            p.relative_to(root).as_posix()
            for p in files if p.name.startswith(("session-", "session_"))
        ),
        "temporary_files": sorted(
            p.relative_to(root).as_posix() for p in files if p.name.endswith((".tmp", ".part"))
        ),
    }
    db = root / "cache.sqlite"
    if not db.exists():
        result.update({"freelist": 0, "sqlite_bytes": 0})
        return result
    result["sqlite_bytes"] = db.stat().st_size
    if label == "final_shutdown":
        with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as db_conn:
            result["freelist"] = int(db_conn.execute("PRAGMA freelist_count").fetchone()[0])
            result["page_size"] = int(db_conn.execute("PRAGMA page_size").fetchone()[0])
    for suffix in ("-wal", "-shm", "-journal"):
        path = root / f"cache.sqlite{suffix}"
        result[f"{suffix[1:]}_bytes"] = path.stat().st_size if path.exists() else 0
    return result


def run_json_process(command: list[str], *, cwd: Path, timeout_s: float) -> dict[str, Any]:
    from .worker_monitor import WorkerMonitor

    empty_cache = not (cwd / ".blastradius").exists()
    diagnostic_dir = os.environ.get("BLASTRADIUS_DIAGNOSTIC_DIR")

    def record_parent(event: str, **extra: Any) -> None:
        if not diagnostic_dir:
            return
        path = Path(diagnostic_dir) / "parent_lifecycle.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"event": event, "wall_s": round(time.perf_counter() - started, 4), **extra}
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")
            handle.flush()

    started = time.perf_counter()
    process = subprocess.Popen(
        command,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=os.name != "nt",
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    watcher = WorkerMonitor(process.pid, cwd, storage=empty_cache)
    resources: dict[str, Any] = {"empty_cache": empty_cache}
    record_parent("spawn", pid=process.pid, command=command)
    try:
        stdout, stderr = process.communicate(timeout=timeout_s)
        wall = round(time.perf_counter() - started, 4)
    except subprocess.TimeoutExpired as exc:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True, check=False, timeout=5,
            )
        else:
            os.kill(-process.pid, signal.SIGTERM)
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate(timeout=5)
        # taskkill may report a race (the process exited between timeout and
        # tree termination).  The authoritative cleanup check is that the
        # process has actually exited; a live process is never accepted.
        cleaned = process.poll() is not None
        record_parent("timeout", pid=process.pid, returncode=process.returncode)
        return {
            "status": "TIMEOUT", "resources": resources,
            "wall_s": round(time.perf_counter() - started, 4),
            "stdout": stdout or exc.stdout or "",
            "stderr": stderr or exc.stderr or "",
            "returncode": process.returncode,
            "timeout_s": timeout_s,
            "cleanup": "process-tree-terminated" if cleaned else "cleanup-unverified",
        }
    finally:
        resources.update(watcher.finish())
        if process.poll() is not None:
            record_parent("exit", pid=process.pid, returncode=process.returncode)
    output = stdout.strip().splitlines()
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return {
            "status": "FAIL", "wall_s": wall, "resources": resources,
            "returncode": process.returncode, "error": f"invalid JSON output: {exc.msg}",
            "stdout_tail": output[-5:], "stderr_tail": stderr.strip().splitlines()[-5:],
        }
    if not isinstance(payload, dict):
        return {
            "status": "FAIL", "wall_s": wall, "resources": resources,
            "returncode": process.returncode, "error": "JSON output is not an object",
            "stdout_tail": output[-5:], "stderr_tail": stderr.strip().splitlines()[-5:],
        }
    application_status = payload.get("status")
    application_error = payload.get("error") is not None or application_status == "error" or (
        isinstance(application_status, str) and application_status.upper() in {"ERROR", "FAIL"}
    )
    return {
        "status": "PASS" if process.returncode == 0 and not application_error else "FAIL",
        "wall_s": wall, "resources": resources,
        "returncode": process.returncode,
        "payload": payload,
        "stdout_tail": output[-5:],
        "stderr_tail": stderr.strip().splitlines()[-5:],
    }
