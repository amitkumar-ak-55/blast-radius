"""Parse Claude Code stream-json and Codex exec JSONL transcripts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_GREP_READ_NAMES = {
    "read",
    "read_file",
    "grep",
    "glob",
    "rg",
    "search",
    "find_by_name",
    "grep_search",
    "view_file",
    "list_directory",
    "search_file_content",
}
_EDIT_NAMES = {
    "edit",
    "write",
    "edit_file",
    "write_file",
    "replace",
    "replace_file_content",
    "multi_replace_file_content",
    "notebookedit",
}


def _is_mcp_tool(name: str) -> bool:
    low = name.lower()
    return (
        low.startswith("mcp__")
        or "get_blast_radius" in low
        or "verify_edit_impact" in low
        or "blastradius" in low
    )


def _is_grep_read(name: str) -> bool:
    low = name.lower()
    return low in _GREP_READ_NAMES or any(k in low for k in ("grep", "glob", "read_file"))


def _is_edit(name: str) -> bool:
    low = name.lower()
    return low in _EDIT_NAMES or any(k in low for k in ("edit", "write_file", "replace_file"))


def _is_shell_edit(cmd: str) -> bool:
    low = cmd.lower()
    return any(
        k in low
        for k in (
            "apply_patch",
            "set-content",
            "out-file",
            "sed -i",
            "write_text(",
            "open(",
            " > ",
        )
    )


def _extract_error_snippet(err: Any) -> str:
    msg = err.get("message", "") if isinstance(err, dict) else str(err)
    return " ".join(str(msg).split())[:120]


def _codex_mcp_outcome(item: dict[str, Any]) -> tuple[bool, bool, int, str | None]:
    """Return ``(completed, is_err_or_ambig, payload_chars, err_snippet)`` for Codex MCP."""
    status = str(item.get("status", "")).lower()
    err = item.get("error")
    res = item.get("result")
    if status == "failed" or err is not None:
        return False, False, 0, _extract_error_snippet(err or "failed")
    payload_chars = len(json.dumps(res, separators=(",", ":"))) if res is not None else 0
    if (status == "completed" or not status) and res is not None and payload_chars > 0:
        is_err_or_ambig = False
        if isinstance(res, dict):
            for c in res.get("content", []) or []:
                if isinstance(c, dict) and isinstance(c.get("text"), str):
                    try:
                        parsed = json.loads(c["text"])
                        if isinstance(parsed, dict) and (
                            "error" in parsed or parsed.get("ambiguous")
                        ):
                            is_err_or_ambig = True
                    except json.JSONDecodeError:
                        pass
        return True, is_err_or_ambig, payload_chars, None
    return False, False, 0, None


def parse_transcript(
    transcript_text: str,
    *,
    hook_state_path: Path | None = None,
    total_wall_s: float = 0.0,
) -> dict[str, Any]:
    """Extract token counts, turns, tool usage, MCP timing, and hook stats from JSONL."""
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cache_write_tokens = 0
    turns = 0
    grep_read_calls = 0
    mcp_completed_calls = 0
    mcp_plan_delivered_calls = 0
    mcp_error_or_ambiguous_calls = 0
    mcp_failed_calls = 0
    mcp_timed_out_calls = 0
    mcp_payload_chars = 0
    mcp_error_messages: list[str] = []
    pending_mcp: dict[str, int] = {}
    first_edit_idx: int | None = None
    first_mcp_idx: int | None = None
    tool_seq = 0
    result_usage_seen = False
    codex_seen = False
    session_id: str | None = None

    for raw_line in transcript_text.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue

        ev_type = str(event.get("type", ""))
        if isinstance(event.get("session_id"), str) and not session_id:
            session_id = str(event["session_id"])
        # Gemini CLI stream-json
        if ev_type == "message" and event.get("role") == "assistant":
            turns += 1
        elif ev_type == "tool_use":
            tname = str(event.get("tool_name", ""))
            if _is_mcp_tool(tname):
                mcp_completed_calls += 1
                if first_mcp_idx is None:
                    first_mcp_idx = tool_seq
            elif _is_grep_read(tname):
                grep_read_calls += 1
            elif _is_edit(tname) and first_edit_idx is None:
                first_edit_idx = tool_seq
            elif tname == "run_shell_command":
                params = event.get("parameters", {})
                cmd = str(params.get("command", "")) if isinstance(params, dict) else ""
                if any(k in cmd.lower() for k in ("rg ", "grep ", "findstr", "select-string")):
                    grep_read_calls += 1
                if _is_shell_edit(cmd) and first_edit_idx is None:
                    first_edit_idx = tool_seq
            tool_seq += 1
        # Claude Code stream-json
        elif ev_type == "assistant":
            turns += 1
            msg = event.get("message", {})
            if isinstance(msg, dict):
                usage = msg.get("usage", {})
                if isinstance(usage, dict) and not result_usage_seen:
                    input_tokens += int(usage.get("input_tokens", 0) or 0)
                    output_tokens += int(usage.get("output_tokens", 0) or 0)
                    cache_read_tokens += int(usage.get("cache_read_input_tokens", 0) or 0)
                    cache_write_tokens += int(usage.get("cache_creation_input_tokens", 0) or 0)
                for block in msg.get("content", []) or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        tool_name = str(block.get("name", ""))
                        if _is_mcp_tool(tool_name):
                            mcp_completed_calls += 1
                            if first_mcp_idx is None:
                                first_mcp_idx = tool_seq
                        elif _is_grep_read(tool_name):
                            grep_read_calls += 1
                        elif _is_edit(tool_name) and first_edit_idx is None:
                            first_edit_idx = tool_seq
                        tool_seq += 1
        elif ev_type == "result":
            if "num_turns" in event:
                turns = int(event["num_turns"] or turns)
            usage = event.get("usage", {})
            stats = event.get("stats", {})
            if isinstance(usage, dict) and usage:
                result_usage_seen = True
                input_tokens = int(usage.get("input_tokens", input_tokens) or 0)
                output_tokens = int(usage.get("output_tokens", output_tokens) or 0)
                cache_read_tokens = int(
                    usage.get("cache_read_input_tokens", cache_read_tokens) or 0
                )
                cache_write_tokens = int(
                    usage.get("cache_creation_input_tokens", cache_write_tokens) or 0
                )
            elif isinstance(stats, dict) and stats:
                result_usage_seen = True
                input_tokens = int(stats.get("input_tokens", input_tokens) or 0)
                output_tokens = int(stats.get("output_tokens", output_tokens) or 0)
                cache_read_tokens = int(stats.get("cached", cache_read_tokens) or 0)
        # Codex exec --json
        elif ev_type == "turn.completed":
            turns += 1
            codex_seen = True
            usage = event.get("usage", {})
            if isinstance(usage, dict):
                input_tokens += int(usage.get("input_tokens", 0) or 0)
                output_tokens += int(usage.get("output_tokens", 0) or 0)
                cache_read_tokens += int(usage.get("cached_input_tokens", 0) or 0)
        elif ev_type in ("item.completed", "item.started"):
            item = event.get("item", {})
            if isinstance(item, dict) and ev_type == "item.started":
                if str(item.get("type", "")) == "mcp_tool_call":
                    iid = str(item.get("id", "") or f"seq_{tool_seq}")
                    pending_mcp[iid] = tool_seq
            elif isinstance(item, dict) and ev_type == "item.completed":
                itype = str(item.get("type", ""))
                if itype == "mcp_tool_call":
                    iid = str(item.get("id", ""))
                    pending_mcp.pop(iid, None)
                    ok, is_err_amb, pchars, err_msg = _codex_mcp_outcome(item)
                    if ok:
                        mcp_completed_calls += 1
                        mcp_payload_chars += pchars
                        if is_err_amb:
                            mcp_error_or_ambiguous_calls += 1
                        else:
                            mcp_plan_delivered_calls += 1
                            if first_mcp_idx is None:
                                first_mcp_idx = tool_seq
                    else:
                        mcp_failed_calls += 1
                        if err_msg and "timed out" in err_msg.lower():
                            mcp_timed_out_calls += 1
                        if err_msg and err_msg not in mcp_error_messages:
                            mcp_error_messages.append(err_msg)
                    tool_seq += 1
                elif itype == "command_execution":
                    cmd = str(item.get("command", ""))
                    low = cmd.lower()
                    if any(k in low for k in ("rg ", "grep ", "findstr", "select-string", "cat ")):
                        grep_read_calls += 1
                    if _is_shell_edit(cmd) and first_edit_idx is None:
                        first_edit_idx = tool_seq
                    tool_seq += 1
                elif itype == "file_change":
                    if first_edit_idx is None:
                        first_edit_idx = tool_seq
                    tool_seq += 1

    if pending_mcp:
        mcp_timed_out_calls += len(pending_mcp)
        mcp_failed_calls += len(pending_mcp)
        if "unclosed_mcp_tool_call_timeout" not in mcp_error_messages:
            mcp_error_messages.append("unclosed_mcp_tool_call_timeout")

    hook_invocations = 0
    hook_blocks = 0
    hook_overhead_s = 0.0
    if hook_state_path and hook_state_path.is_file():
        try:
            hdata = json.loads(hook_state_path.read_text(encoding="utf-8"))
            invs = hdata.get("invocations", [])
            if isinstance(invs, list):
                hook_invocations = len(invs)
                hook_blocks = sum(1 for item in invs if item.get("blocked"))
                hook_overhead_s = round(
                    sum(float(item.get("latency_s", 0.0) or 0.0) for item in invs), 4
                )
        except (OSError, json.JSONDecodeError):
            pass

    mcp_before_edit = (
        first_mcp_idx is not None and (first_edit_idx is None or first_mcp_idx < first_edit_idx)
    )
    if codex_seen:
        # Codex usage.input_tokens already includes cached_input_tokens.
        total_tokens = input_tokens + output_tokens
    else:
        total_tokens = input_tokens + output_tokens + cache_read_tokens + cache_write_tokens
    llm_and_agent_s = round(max(0.0, total_wall_s - hook_overhead_s), 4)
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "total_tokens": total_tokens,
        "turns": turns,
        "grep_read_calls": grep_read_calls,
        "mcp_calls": mcp_completed_calls,
        "mcp_completed_calls": mcp_completed_calls,
        "mcp_plan_delivered_calls": mcp_plan_delivered_calls,
        "mcp_error_or_ambiguous_calls": mcp_error_or_ambiguous_calls,
        "mcp_failed_calls": mcp_failed_calls,
        "mcp_timed_out_calls": mcp_timed_out_calls,
        "mcp_payload_chars": mcp_payload_chars,
        "mcp_error_messages": mcp_error_messages,
        "mcp_called_before_first_edit": mcp_before_edit,
        "hook_invocations": hook_invocations,
        "hook_blocks": hook_blocks,
        "total_wall_s": round(total_wall_s, 4),
        "blastradius_overhead_s": hook_overhead_s,
        "llm_and_agent_s": llm_and_agent_s,
        "session_id": session_id,
    }
