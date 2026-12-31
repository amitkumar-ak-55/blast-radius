"""Compact SQLite ``target_index`` builder and cold read-only lookup for PreToolUse GPS."""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from blastradius.indexer import FileFacts
from blastradius.sqlite_errors import _SCHEMA_VERSION, run_sqlite_read_with_retry

_CONF_CODE = {"direct": "d", "via-import": "v"}
_CODE_CONF = {"d": "direct", "v": "via-import"}
_TYPE_CODE = {
    "call": "c",
    "import": "i",
    "inheritance": "h",
    "jsx_prop": "j",
    "jsx_prop_slot": "s",
    "api_contract": "a",
}
_CODE_TYPE = {v: k for k, v in _TYPE_CODE.items()}


def _def_rows_for_file(facts: FileFacts | None) -> list[list[Any]]:
    if facts is None:
        return []
    rows = sorted(
        facts.definitions,
        key=lambda d: (
            max(1, int(d.line_start) - len(d.decorators)),
            int(d.line_end),
            d.qualified_name,
        ),
    )
    return [
        [
            defn.qualified_name,
            defn.name,
            defn.kind,
            max(1, int(defn.line_start) - len(defn.decorators)),
            int(defn.line_end),
        ]
        for defn in rows
    ]


def _route_rows_for_file(facts: FileFacts | None) -> list[list[Any]]:
    if facts is None:
        return []
    eps = sorted(
        (ep for ep in facts.contract_endpoints if ep.role == "server"),
        key=lambda ep: (int(ep.line), ep.path, ep.method.upper()),
    )
    return [[ep.method.upper(), ep.path, ep.symbol, int(ep.line)] for ep in eps]


def build_target_index_rows(
    resolution: Any,
    file_facts: Mapping[str, FileFacts],
) -> list[tuple[str, bytes]]:
    """Build ``(target_file, payload_zlib)`` rows for files with >= 1 confirmed caller."""
    edges = getattr(resolution, "edges", ())
    resolved_routes = getattr(resolution, "resolved_routes", {}) or {}
    if not edges and not resolved_routes:
        return []

    by_file: dict[str, dict[str, list[list[Any]]]] = {}
    seen: dict[tuple[str, str, str, int, str], None] = {}
    for edge in edges:
        tf = getattr(edge, "target_file", "")
        if not tf:
            continue
        conf = getattr(edge, "confidence", "")
        etype = getattr(edge, "edge_type", "")
        if conf not in ("direct", "via-import") and etype != "api_contract":
            continue
        if etype == "import":
            continue
        tname = getattr(edge, "target_name", "")
        sf = getattr(edge, "source_file", "")
        sline = int(getattr(edge, "source_line", 0))
        sname = getattr(edge, "source_name", "")
        if not sf or not tname:
            continue
        dedup_key = (tf, tname, sf, sline, sname)
        if dedup_key in seen:
            continue
        seen[dedup_key] = None
        by_file.setdefault(tf, {}).setdefault(tname, []).append(
            [sf, sline, sname, _CONF_CODE.get(conf, conf), _TYPE_CODE.get(etype, etype)]
        )

    # Match non-test client/server HTTP contract endpoints (mounted routes + rewritten clients)
    # when unambiguous, matching BlastGraph._populate_contracts.
    if file_facts:
        from blastradius.mounted_routes import mounted_server_endpoints

        srv_by_path: dict[str, list[Any]] = {}
        extra_cli = tuple(getattr(resolution, "extra_client_endpoints", ()) or ())
        overridden_cli = {(ep.file, int(ep.line)) for ep in extra_cli}
        cli_eps: list[tuple[str, Any]] = [(ep.file, ep) for ep in extra_cli]
        for ep in mounted_server_endpoints(file_facts.values(), resolved_routes):
            srv_by_path.setdefault(str(getattr(ep, "path", "")), []).append(ep)
        for posix_file, facts in file_facts.items():
            for ep in facts.contract_endpoints:
                if ep.role == "server":
                    srv_by_path.setdefault(ep.path, []).append(ep)
                elif ep.role == "client" and (posix_file, int(ep.line)) not in overridden_cli:
                    cli_eps.append((posix_file, ep))
        for cli_file, cli_ep in cli_eps:
            c_meth = cli_ep.method.upper()
            cands = [
                s for s in srv_by_path.get(cli_ep.path, [])
                if s.method.upper() == c_meth or s.method.upper() == "ANY" or c_meth == "ANY"
            ]
            uniq_cands = list({(s.file, s.symbol, s.method.upper()): s for s in cands}.values())
            if c_meth == "ANY" and len(uniq_cands) > 1:
                get_cands = [s for s in uniq_cands if s.method.upper() == "GET"]
                if len(get_cands) == 1:
                    uniq_cands = get_cands
            if len(uniq_cands) != 1:
                continue
            srv_ep = uniq_cands[0]
            tf = srv_ep.file
            tname = srv_ep.symbol or f"{srv_ep.method.upper()} {srv_ep.path}".strip()
            if not tf or not tname:
                continue
            dedup_key = (tf, tname, cli_file, int(cli_ep.line), cli_ep.symbol)
            if dedup_key in seen:
                continue
            seen[dedup_key] = None
            by_file.setdefault(tf, {}).setdefault(tname, []).append(
                [cli_file, int(cli_ep.line), cli_ep.symbol, "d", _TYPE_CODE["api_contract"]]
            )

    out: list[tuple[str, bytes]] = []
    for tf in sorted(by_file):
        callers_map = by_file[tf]
        file_table: list[str] = []
        file_idx: dict[str, int] = {}
        sorted_callers: dict[str, list[list[Any]]] = {}
        for tname in sorted(callers_map):
            items = callers_map[tname]
            items.sort(
                key=lambda c: (0 if c[3] == "d" else 1, str(c[0]), int(c[1]), str(c[2]))
            )
            packed_items: list[list[Any]] = []
            for sf, sline, _sname, c_code, t_code in items:
                idx = file_idx.get(sf)
                if idx is None:
                    idx = len(file_table)
                    file_idx[sf] = idx
                    file_table.append(sf)
                packed_items.append([idx, sline, c_code, t_code])
            sorted_callers[tname] = packed_items
        tf_facts = file_facts.get(tf)
        payload = {
            "files": file_table,
            "defs": _def_rows_for_file(tf_facts),
            "routes": _route_rows_for_file(tf_facts),
            "callers": sorted_callers,
        }
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        out.append((tf, zlib.compress(raw, level=9)))
    return out


def read_target_index_row(db_path: Path, target_file: str) -> dict[str, Any] | None:
    """Read and decode a single ``target_index`` row read-only; return None if unavailable."""
    if not db_path.is_file():
        return None

    def _query() -> bytes | None:
        with closing(
            sqlite3.connect(
                f"{db_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=1.0,
            )
        ) as conn:
            ver_row = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            if ver_row is None or str(ver_row[0]) != _SCHEMA_VERSION:
                return None
            row = conn.execute(
                "SELECT payload_zlib FROM target_index WHERE target_file = ?",
                (target_file,),
            ).fetchone()
            return bytes(row[0]) if row is not None else None

    try:
        blob = run_sqlite_read_with_retry(_query)
        if blob is None:
            return None
        decoded = json.loads(zlib.decompress(blob).decode("utf-8"))
        if not isinstance(decoded, dict):
            return None
        files = decoded.pop("files", None)
        if isinstance(files, list) and isinstance(decoded.get("callers"), dict):
            expanded: dict[str, list[list[Any]]] = {}
            for tname, items in decoded["callers"].items():
                expanded[tname] = [
                    [
                        files[int(c[0])] if isinstance(c[0], int) else c[0],
                        c[1],
                        "",
                        _CODE_CONF.get(str(c[2]), c[2]),
                        _CODE_TYPE.get(str(c[3]), c[3]),
                    ]
                    for c in items
                ]
            decoded["callers"] = expanded
        return decoded
    except (OSError, sqlite3.Error, zlib.error, ValueError, TypeError, IndexError):
        return None
