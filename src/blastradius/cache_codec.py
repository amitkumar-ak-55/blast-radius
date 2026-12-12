"""Compact binary cache framing and stripped dataclass serialization."""

from __future__ import annotations

import json
import struct
import zlib
from collections.abc import Callable
from dataclasses import MISSING, fields, is_dataclass
from typing import Any, Literal, TypeVar

from blastradius.extractors.models import (
    AttrAccessRef,
    BlindSpot,
    FactoryReturn,
    HttpClientCall,
    HttpClientDef,
    JsxPropRef,
    MockRef,
    NextRewrite,
    deserialize_component_prop_spec,
    deserialize_db_table_def,
    deserialize_db_table_ref,
    deserialize_depends_ref,
    deserialize_mount_helper_call,
    deserialize_mount_helper_def,
    deserialize_pydantic_model,
    deserialize_route_declaration,
    deserialize_router_init,
    deserialize_router_mount,
    deserialize_server_action_def,
    deserialize_server_action_ref,
    deserialize_structured_type,
    deserialize_structured_usage,
    deserialize_sys_path_mutation,
)
from blastradius.indexer import (
    Assignment,
    CallSite,
    ContractEndpoint,
    Definition,
    EnvKeyRef,
    FileFacts,
    ImportInfo,
    StateAccess,
    TypeRef,
)

CACHE_MAGIC = b"BRCH"
_HEADER_FMT = ">4sI"
_HEADER_SIZE = struct.calcsize(_HEADER_FMT)
_ZLIB_LEVEL = 6
_T = TypeVar("_T")


def _map_plain(fn: Callable[[dict[str, Any]], _T], data: dict[str, Any], key: str) -> list[_T]:
    return [fn(item) for item in data.get(key, [])]


def _map_owned(
    fn: Callable[[dict[str, Any], str], _T], data: dict[str, Any], key: str, owner: str
) -> list[_T]:
    return [fn(item, owner) for item in data.get(key, [])]


def encode_binary_payload(magic: bytes, version: int, payload: Any) -> bytes:
    """Serialize ``payload`` as deterministic JSON and compress with raw binary zlib."""
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return struct.pack(_HEADER_FMT, magic, version) + zlib.compress(raw, level=_ZLIB_LEVEL)


def decode_binary_payload(raw: bytes, magic: bytes, version: int) -> Any | None:
    """Verify magic/version header and decompress a binary cache payload."""
    if len(raw) < _HEADER_SIZE:
        return None
    try:
        hdr_magic, hdr_ver = struct.unpack(_HEADER_FMT, raw[:_HEADER_SIZE])
        if hdr_magic != magic or hdr_ver != version:
            return None
        return json.loads(zlib.decompress(raw[_HEADER_SIZE:]))
    except (struct.error, zlib.error, ValueError, UnicodeDecodeError):
        return None


def compact_dataclass(obj: Any, file_owner: str = "") -> dict[str, Any]:
    """Convert a dataclass instance to a dict omitting default/empty values and owner file."""
    out: dict[str, Any] = {}
    for fld in fields(obj):
        val = getattr(obj, fld.name)
        if fld.name == "file" and file_owner and val == file_owner:
            continue
        if fld.default is not MISSING and type(val) is type(fld.default) and val == fld.default:
            continue
        if fld.default is MISSING and (
            (isinstance(val, str) and not val)
            or (isinstance(val, (tuple, list, dict)) and not val)
        ):
            continue
        out[fld.name] = _compact_value(val, file_owner)
    return out


def _compact_value(val: Any, file_owner: str) -> Any:
    if is_dataclass(val) and not isinstance(val, type):
        return compact_dataclass(val, file_owner)
    if isinstance(val, (list, tuple)):
        return [_compact_value(item, file_owner) for item in val]
    if isinstance(val, dict):
        return {k: _compact_value(v, file_owner) for k, v in val.items()}
    return val


def _compact_import(imp: ImportInfo, file_owner: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "module": imp.module,
        "names": [[n, a] if a is not None else [n] for n, a in imp.names],
        "line": imp.line,
    }
    if not imp.is_from:
        out["is_from"] = False
    if imp.file != file_owner:
        out["file"] = imp.file
    return out


def compact_serialize_file_facts(facts: FileFacts) -> dict[str, Any]:
    """Serialize FileFacts omitting empty fields, default scalars, and repeated file paths."""
    owner = facts.file
    out: dict[str, Any] = {"file": owner}
    if facts.language != "python":
        out["language"] = facts.language
    if facts.line_count:
        out["line_count"] = facts.line_count
    if facts.parse_status != "ok":
        out["parse_status"] = facts.parse_status
    if facts.parse_error is not None:
        out["parse_error"] = facts.parse_error
    for bool_key in ("is_client_component", "is_server_module", "has_use_server"):
        if getattr(facts, bool_key):
            out[bool_key] = True
    for str_key in ("default_export", "app_router_role"):
        if val := getattr(facts, str_key):
            out[str_key] = val
    for raw_list_key in ("exported_names", "warnings", "string_refs"):
        if lst := getattr(facts, raw_list_key):
            out[raw_list_key] = list(lst)
    if facts.imports:
        out["imports"] = [_compact_import(i, owner) for i in facts.imports]
    if facts.reexports:
        out["reexports"] = [_compact_import(i, owner) for i in facts.reexports]
    dc_fields = (
        "definitions", "calls", "type_refs", "assignments", "env_refs", "state_accesses",
        "contract_endpoints", "depends_refs", "router_inits", "router_mounts",
        "mount_helpers", "mount_helper_calls", "route_declarations", "factory_returns",
        "pydantic_models", "attr_accesses", "db_table_defs", "db_table_refs",
        "structured_types", "structured_usages", "server_action_defs", "server_action_refs",
        "jsx_props", "component_props", "http_client_defs", "http_client_calls",
        "mock_refs", "next_rewrites", "blind_spots", "sys_path_mutations",
    )
    for name in dc_fields:
        if items := getattr(facts, name):
            out[name] = [compact_dataclass(item, owner) for item in items]
    return out


def _deserialize_import(data: dict[str, Any], owner: str) -> ImportInfo:
    return ImportInfo(
        module=str(data["module"]),
        names=[
            (str(n[0]), None if len(n) < 2 or n[1] is None else str(n[1]))
            for n in data.get("names", [])
        ],
        file=str(data.get("file", owner)),
        line=int(data["line"]),
        is_from=bool(data.get("is_from", True)),
    )


def decode_compact_endpoint(data: dict[str, Any], owner: str = "") -> ContractEndpoint:
    """Reconstruct a ``ContractEndpoint`` from compact cached data."""
    return ContractEndpoint(
        protocol=str(data["protocol"]), role=str(data["role"]), method=str(data["method"]),
        path=str(data.get("path", "")), symbol=str(data.get("symbol", "")),
        file=str(data.get("file", owner)), line=int(data["line"]),
    )


def deserialize_compact_file_facts(data: dict[str, Any]) -> FileFacts:
    """Reconstruct FileFacts from either compact or legacy serialized dict payloads."""
    owner = str(data["file"])
    parse_status: Literal["ok", "parse_error_stale"] = (
        "parse_error_stale" if data.get("parse_status") == "parse_error_stale" else "ok"
    )
    return FileFacts(
        file=owner,
        language=str(data.get("language", "python")),
        line_count=int(data.get("line_count", 0)),
        definitions=[
            Definition(
                name=str(d["name"]), qualified_name=str(d["qualified_name"]),
                file=str(d.get("file", owner)), line_start=int(d["line_start"]),
                line_end=int(d["line_end"]), kind=str(d["kind"]),
                signature=str(d.get("signature", "")), docstring=str(d.get("docstring", "")),
                decorators=list(d.get("decorators", [])),
                base_classes=list(d.get("base_classes", [])),
                parameter_annotations=dict(d.get("parameter_annotations", {})),
                return_annotation=str(d.get("return_annotation", "")),
            )
            for d in data.get("definitions", [])
        ],
        imports=[_deserialize_import(i, owner) for i in data.get("imports", [])],
        calls=[
            CallSite(
                raw_name=str(c["raw_name"]), file=str(c.get("file", owner)),
                line=int(c["line"]), enclosing_function=str(c.get("enclosing_function", "")),
                snippet=str(c.get("snippet", "")), receiver_type=str(c.get("receiver_type", "")),
                locally_shadowed=bool(c.get("locally_shadowed", False)),
            )
            for c in data.get("calls", [])
        ],
        type_refs=[
            TypeRef(
                raw_name=str(t["raw_name"]), file=str(t.get("file", owner)),
                line=int(t["line"]), enclosing_function=str(t.get("enclosing_function", "")),
                snippet=str(t.get("snippet", "")),
            )
            for t in data.get("type_refs", [])
        ],
        assignments=[
            Assignment(
                name=str(a["name"]), file=str(a.get("file", owner)),
                line=int(a["line"]), value_source=str(a.get("value_source", "")),
            )
            for a in data.get("assignments", [])
        ],
        env_refs=[
            EnvKeyRef(
                key=str(e["key"]), file=str(e.get("file", owner)), line=int(e["line"]),
                enclosing_function=str(e.get("enclosing_function", "")),
                access_kind=str(e["access_kind"]), snippet=str(e.get("snippet", "")),
            )
            for e in data.get("env_refs", [])
        ],
        state_accesses=[
            StateAccess(
                symbol_name=str(s["symbol_name"]), file=str(s.get("file", owner)),
                line=int(s["line"]), enclosing_function=str(s.get("enclosing_function", "")),
                access_kind=str(s["access_kind"]), snippet=str(s.get("snippet", "")),
            )
            for s in data.get("state_accesses", [])
        ],
        contract_endpoints=_map_owned(decode_compact_endpoint, data, "contract_endpoints", owner),
        string_refs=[(str(s[0]), int(s[1]), str(s[2])) for s in data.get("string_refs", [])],
        exported_names=[str(e) for e in data.get("exported_names", [])],
        default_export=str(data.get("default_export", "")),
        reexports=[_deserialize_import(i, owner) for i in data.get("reexports", [])],
        parse_status=parse_status,
        parse_error=None if data.get("parse_error") is None else str(data["parse_error"]),
        depends_refs=_map_plain(deserialize_depends_ref, data, "depends_refs"),
        router_inits=_map_plain(deserialize_router_init, data, "router_inits"),
        router_mounts=_map_plain(deserialize_router_mount, data, "router_mounts"),
        mount_helpers=_map_plain(deserialize_mount_helper_def, data, "mount_helpers"),
        mount_helper_calls=_map_plain(deserialize_mount_helper_call, data, "mount_helper_calls"),
        route_declarations=_map_plain(deserialize_route_declaration, data, "route_declarations"),
        factory_returns=[
            FactoryReturn(str(fr.get("factory_symbol", "")), str(fr.get("returned_symbol", "")),
                          int(fr["line"]))
            for fr in data.get("factory_returns", [])
        ],
        pydantic_models=_map_plain(deserialize_pydantic_model, data, "pydantic_models"),
        attr_accesses=[
            AttrAccessRef(
                var_name=str(a["var_name"]), attr_name=str(a["attr_name"]),
                receiver_type=str(a["receiver_type"]),
                enclosing_function=str(a.get("enclosing_function", "")),
                file=str(a.get("file", owner)), line=int(a["line"]),
                snippet=str(a.get("snippet", "")),
            )
            for a in data.get("attr_accesses", [])
        ],
        db_table_defs=_map_owned(deserialize_db_table_def, data, "db_table_defs", owner),
        db_table_refs=_map_owned(deserialize_db_table_ref, data, "db_table_refs", owner),
        structured_types=_map_plain(deserialize_structured_type, data, "structured_types"),
        structured_usages=_map_owned(
            deserialize_structured_usage, data, "structured_usages", owner
        ),
        is_client_component=bool(data.get("is_client_component", False)),
        is_server_module=bool(data.get("is_server_module", False)),
        has_use_server=bool(data.get("has_use_server", False)),
        app_router_role=str(data.get("app_router_role", "")),
        server_action_defs=_map_owned(
            deserialize_server_action_def, data, "server_action_defs", owner
        ),
        server_action_refs=_map_owned(
            deserialize_server_action_ref, data, "server_action_refs", owner
        ),
        jsx_props=[
            JsxPropRef(
                component_name=str(j["component_name"]), prop_name=str(j["prop_name"]),
                enclosing_function=str(j.get("enclosing_function", "")),
                file=str(j.get("file", owner)), line=int(j["line"]),
                snippet=str(j.get("snippet", "")),
            )
            for j in data.get("jsx_props", [])
        ],
        component_props=_map_plain(deserialize_component_prop_spec, data, "component_props"),
        http_client_defs=[
            HttpClientDef(
                var_name=str(hd["var_name"]), base_url=str(hd.get("base_url", "")),
                is_exported=bool(hd.get("is_exported", False)),
                is_default=bool(hd.get("is_default", False)),
                file=str(hd.get("file", owner)), line=int(hd["line"]),
            )
            for hd in data.get("http_client_defs", [])
        ],
        http_client_calls=[
            HttpClientCall(
                receiver_var=str(hc["receiver_var"]), method=str(hc["method"]),
                raw_path=str(hc.get("raw_path", "")),
                enclosing_function=str(hc.get("enclosing_function", "")),
                file=str(hc.get("file", owner)), line=int(hc["line"]),
            )
            for hc in data.get("http_client_calls", [])
        ],
        mock_refs=[
            MockRef(str(m["target_module"]), str(m.get("enclosing_function", "")),
                    str(m.get("file", owner)), int(m["line"]), str(m.get("snippet", "")))
            for m in data.get("mock_refs", [])
        ],
        next_rewrites=[
            NextRewrite(str(nr["source"]), str(nr["destination"]),
                        str(nr.get("file", owner)), int(nr["line"]))
            for nr in data.get("next_rewrites", [])
        ],
        blind_spots=[
            BlindSpot(str(bs.get("file", owner)), str(bs.get("enclosing_symbol", "")),
                      int(bs["line"]), str(bs["kind"]), str(bs.get("snippet", "")),
                      str(bs["severity"]))
            for bs in data.get("blind_spots", [])
        ],
        sys_path_mutations=_map_plain(deserialize_sys_path_mutation, data, "sys_path_mutations"),
        warnings=[str(w) for w in data.get("warnings", [])],
    )
