"""Active-session checks for concurrent listing and content freshness."""
import hashlib
import json
import os
from pathlib import Path
from typing import Any


def session_valid(session: dict[str, Any], probe: str, views: list[str]) -> bool:
    """Recheck individual timings and JSON-RPC results from the stored session."""
    from blastradius.core_stdio import _tools

    from .gate_special import _valid_mcp_call

    data = session.get("observed", {})
    calls = session.get("calls", [])
    sizes = data.get("sizes")
    if (session.get("status") != "PASS" or session.get("forced_cleanup") is not False
            or session.get("remaining_sessions") != [] or data.get("schemas") != _tools()
            or not sizes or not all(0 <= size < 200_000 for size in sizes)
            or not 0 <= session.get("initialize_wall_s", 999) < 2
            or not 0 <= session.get("tools_list_wall_s", 999) < 0.1
            or [c["view"] for c in calls] != views):
        return False
    extra = data.get("extra", [])
    if len(extra) != {"": 0, "5": 2, "16": 4}[probe]:
        return False
    starts = {int(k): v for k, v in data["dispatch"].items()}
    ends = {int(k): v for k, v in data["complete"].items()}
    if set(starts) != set(ends) or not all(starts[k] <= ends[k] for k in starts):
        return False
    ids = [3, 4, 5] + [6, 8, 9, 10][:len(extra)]
    for expected, call in zip(ids, calls + extra, strict=True):
        response = call["response"]
        if (response.get("id") != expected or not _valid_mcp_call(response, call["view"])
                or not 0 <= call["wall_s"] < 30 or ends[expected] - starts[expected] >= 30):
            return False
    totals = {_payload(c["response"])["total_affected"] for c in calls + extra[:1]}
    if len(totals) != 1 or min(totals) <= 0:
        return False
    if probe:
        listing = data["overlap"]
        if (listing.get("id") != 7 or listing.get("result", {}).get("tools") != _tools()
                or not starts[6] <= starts[7] <= ends[7] < ends[6]
                or ends[7] - starts[7] >= 0.1):
            return False
        for i, call in enumerate(extra[1:]):
            name = "get_image_type_from_bytex" if i == 1 else "get_image_type_from_bytes"
            expected_source = {"name": name, "line": 4, "file": "backend/onyx/utils/b64.py"}
            if expected_source not in _payload(call["response"]).get("source", []):
                return False
    if probe == "16":
        original, changed, restored = data["hashes"]
        if original == changed or original != restored:
            return False
    return True

def _payload(response: dict[str, Any]) -> dict[str, Any]:
    return json.loads(response["result"]["content"][0]["text"])


def check_session(
    repo: Path, tools: list[Any], calls: list[Any], probe: str,
    dispatch: Any, receive: Any, dispatched: dict[int, float],
    completed: dict[int, float], validate: Any,
) -> dict[str, Any]:
    from blastradius.core_stdio import _tools

    from .gate_adapters import _restore, _write_modified

    folder = repo / ".blastradius/sessions"
    target = "backend/onyx/utils/datetime.py"
    other = "backend/onyx/utils/b64.py"
    results: list[Any] = []
    sizes: list[int] = []

    def sample() -> None:
        sizes.append(sum(f.stat().st_size for f in folder.glob("session_*.json")))

    sample()
    evidence = {"schemas": tools, "sizes": sizes, "extra": results,
                "dispatch": dispatched, "complete": completed}
    valid = tools == _tools() and bool(calls) and all(c["valid"] for c in calls)
    if not valid:
        return dict(evidence, valid=False)
    total = _payload(calls[0]["response"])["total_affected"]
    for call in calls:
        payload = _payload(call["response"])
        valid &= payload["total_affected"] == total > 0 and "sites_by_file" in payload
        if call["view"] != "summary":
            valid &= {"file": target, "line": 17, "name": "datetime_to_utc"} in payload.get(
                "source", []
            )

    def blast(path: str, line: int, view: str) -> int:
        return dispatch("tools/call", {"name": "get_blast_radius", "arguments": {
            "filepath": path, "modified_lines": [line], "repo_path": str(repo),
            "view": view, "max_tokens": 3500,
        }})

    def capture(request: int, view: str) -> dict[str, Any]:
        nonlocal valid
        response = receive(request)
        duration = completed[request] - dispatched[request]
        results.append({"view": view, "wall_s": duration, "response": response})
        sample()
        if not validate(response, view):
            raise ValueError("Invalid compact MCP response")
        valid &= 0 <= duration < 30
        return _payload(response)

    def symbol(name: str) -> bool:
        data = capture(blast(other, 4, "evidence"), "evidence")
        return {"file": other, "line": 4, "name": name} in data.get("source", [])

    if probe:
        repeat = blast(target, 17, "summary")
        listing = dispatch("tools/list", {})
        listed = receive(listing)
        evidence["overlap"] = listed
        repeated = capture(repeat, "summary")
        valid &= listed["result"].get("tools") == tools and repeated["total_affected"] == total
        valid &= completed[listing] < completed[repeat]
        valid &= 0 <= completed[listing] - dispatched[listing] < 0.1
        original = "get_image_type_from_bytes"
        valid = symbol(original) and valid
        if probe == "16":
            path = repo / other
            stat = path.stat()
            before = path.read_bytes()
            renamed = original[:-1] + "x"
            changed = before.replace(original.encode(), renamed.encode(), 1)
            if changed == before or len(changed) != len(before):
                raise ValueError("Invalid freshness mutation")
            try:
                _write_modified(repo, path, changed)
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                valid &= path.stat().st_mtime_ns == stat.st_mtime_ns
                valid = symbol(renamed) and valid
            finally:
                _restore(repo)
            after = path.read_bytes()
            evidence["hashes"] = [hashlib.sha256(b).hexdigest() for b in (before, changed, after)]
            valid = symbol(original) and before == after and valid
    return dict(evidence, valid=valid and max(sizes) < 200_000)
