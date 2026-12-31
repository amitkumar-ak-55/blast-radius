"""Low-overhead stdio transport for the core compact MCP profile."""

from __future__ import annotations

import faulthandler
import json
import os
import sys
import time
from queue import Queue
from threading import Lock, Thread
from typing import Any


_GET_SCHEMA = {
    "type": "object",
    "required": [],
    "properties": {
        "filepath": {"type": "string"},
        "modified_lines": {
            "oneOf": [
                {"type": "integer"},
                {"type": "array", "items": {"type": "integer"}},
                {"type": "string"},
            ]
        },
        "symbol": {"type": "string"},
        "repo_path": {"type": "string"},
        "cap": {"type": "integer", "minimum": 1},
        "change_type": {"type": "string"},
        "mutation_kind": {"type": "string"},
        "max_tokens": {"type": "integer", "minimum": 1},
        "patch_budget": {"type": "integer", "minimum": 1},
        "calibrated": {"type": "boolean"},
        "view": {"type": "string", "enum": ["summary", "evidence", "patch", "plan"]},
    },
    "additionalProperties": False,
}
_VERIFY_SCHEMA = {
    "type": "object",
    "properties": {
        "filepath": {"type": "string"}, "modified_lines": {}, "diff_text": {"type": "string"},
        "test_output": {"type": "string"},
        "failed_tests": {"type": "array", "items": {"type": "string"}},
        "passed_tests": {"type": "array", "items": {"type": "string"}},
        "record_calibration": {"type": "boolean"}, "run_typecheck": {"type": "boolean"},
        "repo_path": {"type": "string"}, "cap": {"type": "integer", "minimum": 1},
    },
    "additionalProperties": False,
}


_server_module: Any | None = None
_server_lock = Lock()


def _trace(event: str, **fields: Any) -> None:
    """Append opt-in JSONL trace when ``BLASTRADIUS_MCP_TRACE_PATH`` is set."""
    trace_path = os.environ.get("BLASTRADIUS_MCP_TRACE_PATH", "").strip()
    if not trace_path:
        return
    try:
        payload = {"ts": round(time.monotonic(), 6), "event": event, **fields}
        with open(trace_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n")
    except OSError:
        return


def _load_server() -> Any:
    global _server_module
    if _server_module is None:
        with _server_lock:
            if _server_module is None:
                from blastradius import server
                from blastradius.snapshot_service import schedule_prewarm

                _server_module = server
                try:
                    repo_root = server.resolve_repo_root()
                    schedule_prewarm(repo_root)
                except (OSError, ValueError) as exc:
                    print(
                        f"[blastradius] warning: prewarm skipped: {exc}",
                        file=sys.stderr,
                    )
    return _server_module


_READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


def _tools() -> list[dict[str, Any]]:
    return [
        {
            "name": "get_blast_radius",
            "description": (
                "Pre-edit blast radius (symbol or filepath+lines; view=plan)."
            ),
            "inputSchema": _GET_SCHEMA,
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "verify_edit_impact",
            "description": (
                "Verify diff containment, AST change type, typecheck diagnostics, and test impact."
            ),
            "inputSchema": _VERIFY_SCHEMA,
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
        },
    ]


def _write(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, sort_keys=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    server = _load_server()

    if name == "get_blast_radius":
        value = server.run_get_blast_radius(
            **dict(arguments), output_profile="compact", profile="core"
        )
    elif name == "verify_edit_impact":
        value = server.run_verify_edit_impact(**arguments, output_profile="compact")
    else:
        raise ValueError(f"unknown core tool: {name}")
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return {"content": [{"type": "text", "text": text}], "structuredContent": value}


def run() -> None:
    """Serve newline-delimited JSON-RPC for the core profile."""
    if os.environ.get("BLASTRADIUS_MCP_TRACE_PATH", "").strip():
        faulthandler.enable(all_threads=True)
    write_lock = Lock()
    prewarm_started = False

    def respond(request: dict[str, Any]) -> None:
        try:
            method = request.get("method")
            request_id = request.get("id")
            if method == "initialize":
                _trace("initialize", id=request_id)
                from blastradius import __version__

                result = {
                    "protocolVersion": request.get("params", {}).get(
                        "protocolVersion", "2024-11-05"
                    ),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "BlastRadius", "version": __version__},
                }
            elif method == "tools/list":
                _trace("tools_list", id=request_id)
                result = {"tools": _tools()}
            elif method == "tools/call":
                params = request.get("params", {})
                t_call0 = time.monotonic()
                _trace("tools_call_start", id=request_id, name=params.get("name", ""))
                result = _call(params.get("name", ""), params.get("arguments", {}))
                _trace(
                    "tools_call_end",
                    id=request_id,
                    name=params.get("name", ""),
                    elapsed_s=round(time.monotonic() - t_call0, 4),
                )
            elif method == "notifications/initialized":
                _trace("notifications_initialized")
                nonlocal prewarm_started
                if not prewarm_started:
                    prewarm_started = True
                    Thread(target=_load_server, daemon=True).start()
                return
            else:
                if request_id is None:
                    return
                with write_lock:
                    _write({
                        "jsonrpc": "2.0", "id": request_id,
                        "error": {"code": -32601, "message": "method not found"},
                    })
                return
            if request_id is not None:
                with write_lock:
                    _write({"jsonrpc": "2.0", "id": request_id, "result": result})
        except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            if request.get("id") is not None:
                with write_lock:
                    _write({
                        "jsonrpc": "2.0", "id": request["id"],
                        "error": {"code": -32603, "message": str(exc)},
                    })
        except Exception as exc:
            if request.get("id") is not None:
                with write_lock:
                    _write({
                        "jsonrpc": "2.0", "id": request["id"],
                        "error": {"code": -32603, "message": str(exc)},
                    })

    # A single analysis owner keeps SQLite connections thread-affine while
    # the protocol thread answers discovery requests during a long analysis.
    work: Queue[dict[str, Any] | None] = Queue(maxsize=8)

    def analyze() -> None:
        while (job := work.get()) is not None:
            respond(job)

    worker = Thread(target=analyze, name="blastradius-core-analysis")
    worker.start()
    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise TypeError("JSON-RPC request must be an object")
                if request.get("method") == "tools/call":
                    work.put(request)
                else:
                    respond(request)
            except (TypeError, json.JSONDecodeError) as exc:
                with write_lock:
                    _write({
                        "jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": str(exc)},
                    })
    finally:
        work.put(None)
        worker.join()
