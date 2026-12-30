"""Semantic contract fingerprinting and 6-condition reverse-consumer skip checks."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

from blastradius.cache_codec import compact_dataclass
from blastradius.incremental_scope import is_special_file
from blastradius.indexer import FileFacts
from blastradius.lazy_facts import FLAG_REEXPORT, FLAG_SYS_PATH, compute_facts_flags


def semantic_contract_fingerprint(facts: FileFacts) -> str:
    """Hash all v1.3 externally visible contract surfaces, ignoring line shifts and bodies."""
    defs = [
        [
            d.name,
            d.qualified_name,
            d.kind,
            d.signature,
            list(d.decorators),
            dict(d.parameter_annotations),
            d.return_annotation,
            list(d.base_classes),
        ]
        for d in facts.definitions
    ]
    server_eps = [
        compact_dataclass(ep, facts.file)
        for ep in facts.contract_endpoints
        if ep.role == "server"
    ]
    payload = {
        "language": facts.language,
        "parse_status": facts.parse_status,
        "definitions": defs,
        "exported_names": list(facts.exported_names),
        "default_export": facts.default_export,
        "reexports": [
            [r.module, [list(x) for x in r.names], r.is_from] for r in facts.reexports
        ],
        "assignments": [
            [a.name, a.value_source]
            for a in facts.assignments
            if a.value_source and not a.name.startswith("_")
        ],
        "component_props": [compact_dataclass(c, facts.file) for c in facts.component_props],
        "structured_types": [compact_dataclass(s, facts.file) for s in facts.structured_types],
        "pydantic_models": [compact_dataclass(p, facts.file) for p in facts.pydantic_models],
        "router_inits": [compact_dataclass(r, facts.file) for r in facts.router_inits],
        "router_mounts": [compact_dataclass(r, facts.file) for r in facts.router_mounts],
        "mount_helpers": [compact_dataclass(m, facts.file) for m in facts.mount_helpers],
        "mount_helper_calls": [
            compact_dataclass(m, facts.file) for m in facts.mount_helper_calls
        ],
        "route_declarations": [compact_dataclass(r, facts.file) for r in facts.route_declarations],
        "factory_returns": [compact_dataclass(f, facts.file) for f in facts.factory_returns],
        "depends_refs": [compact_dataclass(d, facts.file) for d in facts.depends_refs],
        "server_endpoints": server_eps,
        "next_rewrites": [[nr.source, nr.destination] for nr in facts.next_rewrites],
        "app_router_role": facts.app_router_role,
        "is_client_component": facts.is_client_component,
        "is_server_module": facts.is_server_module,
        "has_use_server": facts.has_use_server,
        "server_action_defs": [compact_dataclass(a, facts.file) for a in facts.server_action_defs],
        "db_table_defs": [compact_dataclass(t, facts.file) for t in facts.db_table_defs],
        "sys_path_mutations": [compact_dataclass(m, facts.file) for m in facts.sys_path_mutations],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def outgoing_surface_fingerprint(facts: FileFacts) -> str:
    """Hash outgoing imports, calls, HTTP wrappers, and JSX usages for an edited file."""
    client_eps = [
        [ep.protocol, ep.method, ep.path, ep.symbol]
        for ep in facts.contract_endpoints
        if ep.role == "client"
    ]
    payload = {
        "imports": [[i.module, [list(x) for x in i.names], i.is_from] for i in facts.imports],
        "calls": [[c.raw_name, c.enclosing_function, c.locally_shadowed] for c in facts.calls],
        "assignments": [[a.name, a.value_source] for a in facts.assignments],
        "client_endpoints": client_eps,
        "http_client_defs": [compact_dataclass(h, facts.file) for h in facts.http_client_defs],
        "http_client_calls": [compact_dataclass(h, facts.file) for h in facts.http_client_calls],
        "jsx_props": [
            [j.component_name, j.prop_name, j.enclosing_function] for j in facts.jsx_props
        ],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _strip_line_val(val: object) -> object:
    import dataclasses

    if dataclasses.is_dataclass(val) and not isinstance(val, type):
        return tuple(
            _strip_line_val(getattr(val, fld.name))
            for fld in dataclasses.fields(val)
            if fld.name != "line"
        )
    if isinstance(val, (tuple, list)):
        return tuple(_strip_line_val(x) for x in val)
    return val


def fastapi_surface_unchanged(cf: FileFacts, bf: FileFacts) -> bool:
    """Return True iff FastAPI routes, routers, mounts, and endpoints match (ignoring line)."""
    return (
        _strip_line_val(cf.route_declarations) == _strip_line_val(bf.route_declarations)
        and _strip_line_val(cf.router_inits) == _strip_line_val(bf.router_inits)
        and _strip_line_val(cf.router_mounts) == _strip_line_val(bf.router_mounts)
        and _strip_line_val(cf.mount_helpers) == _strip_line_val(bf.mount_helpers)
        and _strip_line_val(cf.mount_helper_calls) == _strip_line_val(bf.mount_helper_calls)
        and _strip_line_val(cf.contract_endpoints) == _strip_line_val(bf.contract_endpoints)
    )


def _ts_wiring_unchanged(cf: FileFacts, bf: FileFacts) -> bool:
    return (
        [(i.module, tuple(i.names), i.is_from) for i in cf.imports]
        == [(i.module, tuple(i.names), i.is_from) for i in bf.imports]
        and [(r.module, tuple(r.names), r.is_from) for r in cf.reexports]
        == [(r.module, tuple(r.names), r.is_from) for r in bf.reexports]
        and list(cf.exported_names) == list(bf.exported_names)
        and cf.default_export == bf.default_export
        and cf.is_client_component == bf.is_client_component
        and cf.is_server_module == bf.is_server_module
        and cf.has_use_server == bf.has_use_server
        and cf.app_router_role == bf.app_router_role
        and _strip_line_val(cf.http_client_defs) == _strip_line_val(bf.http_client_defs)
        and _strip_line_val(cf.next_rewrites) == _strip_line_val(bf.next_rewrites)
        and _strip_line_val(cf.server_action_defs) == _strip_line_val(bf.server_action_defs)
        and [(r.action_expr, r.trigger_kind, r.enclosing_function) for r in cf.server_action_refs]
        == [(r.action_expr, r.trigger_kind, r.enclosing_function) for r in bf.server_action_refs]
    )


def ts_graph_surface_unchanged(cf: FileFacts, bf: FileFacts) -> bool:
    """Return True iff TS/TSX imports, exports, and HTTP/Next.js surfaces match."""
    return (
        _ts_wiring_unchanged(cf, bf)
        and _strip_line_val(cf.http_client_calls) == _strip_line_val(bf.http_client_calls)
        and _strip_line_val(cf.contract_endpoints) == _strip_line_val(bf.contract_endpoints)
    )


def ts_outgoing_surface_only(cf: FileFacts, bf: FileFacts) -> bool:
    """Return True iff TS/TSX graph wiring & wrapper defs match (only client HTTP calls differ)."""
    return (
        _ts_wiring_unchanged(cf, bf)
        and _strip_line_val([e for e in cf.contract_endpoints if e.role != "client"])
        == _strip_line_val([e for e in bf.contract_endpoints if e.role != "client"])
    )


def has_unchanged_outgoing_surface(cf: FileFacts, bf: FileFacts) -> bool:
    """Return True only when an edited file kept its outgoing imports/calls/HTTP/JSX intact."""
    return outgoing_surface_fingerprint(cf) == outgoing_surface_fingerprint(bf)


def defs_unchanged(cf: FileFacts, bf: FileFacts) -> bool:
    """Return True iff top-level and class definitions/signatures match."""
    return [
        [
            d.name, d.qualified_name, d.kind, d.signature, list(d.decorators),
            dict(d.parameter_annotations), d.return_annotation, list(d.base_classes),
        ]
        for d in cf.definitions
    ] == [
        [
            d.name, d.qualified_name, d.kind, d.signature, list(d.decorators),
            dict(d.parameter_annotations), d.return_annotation, list(d.base_classes),
        ]
        for d in bf.definitions
    ]


def bindings_unchanged(cf: FileFacts, bf: FileFacts) -> bool:
    """Return True iff imports, definition identities, and shadowing bindings match."""
    return (
        [(i.module, tuple(i.names), i.is_from) for i in cf.imports]
        == [(i.module, tuple(i.names), i.is_from) for i in bf.imports]
        and [(d.name, d.qualified_name, d.kind) for d in cf.definitions]
        == [(d.name, d.qualified_name, d.kind) for d in bf.definitions]
        and {a.name for a in cf.assignments} == {a.name for a in bf.assignments}
        and {c.raw_name for c in cf.calls if c.locally_shadowed}
        == {c.raw_name for c in bf.calls if c.locally_shadowed}
    )


def py_consumer_bindings_compatible(cf: FileFacts, bf: FileFacts) -> bool:
    """Return True iff Python edits keep imports, globals, and existing def identities intact."""
    if (
        [(i.module, tuple(i.names), i.is_from) for i in cf.imports]
        != [(i.module, tuple(i.names), i.is_from) for i in bf.imports]
        or {a.name for a in cf.assignments} != {a.name for a in bf.assignments}
    ):
        return False
    bf_defs = {(d.name, d.qualified_name, d.kind) for d in bf.definitions}
    cf_defs = {(d.name, d.qualified_name, d.kind) for d in cf.definitions}
    if not bf_defs.issubset(cf_defs):
        return False
    new_defs = cf_defs - bf_defs
    if not new_defs:
        return True
    from blastradius.indexer import module_path_for_file

    mod_prefix = module_path_for_file(cf.file)
    return all(
        kind == "function" and qname == f"{mod_prefix}.{name}"
        for name, qname, kind in new_defs
    )


def has_newly_resolved_import(
    base_res: object,
    changed: set[str],
    curr_facts: Mapping[str, FileFacts],
    base_facts: Mapping[str, FileFacts],
) -> bool:
    """Return True if any changed file introduced a symbol matching a prior unresolved import."""
    new_names = [
        d.name
        for f in changed
        for d in curr_facts[f].definitions
        if d.name not in {od.name for od in base_facts[f].definitions}
    ]
    if not new_names:
        return False
    raw_loader = getattr(base_res, "_lazy_raw_edges_loader", None)
    if callable(raw_loader):
        raw_loader()
    unresolved = getattr(base_res, "unresolved_imports", {})
    cand_targets = getattr(base_res, "candidate_targets", {})
    return any(
        name in unresolved or f"python:{name}" in cand_targets for name in new_names
    )


def can_skip_reverse_consumers(
    changed: set[str],
    deleted: set[str],
    prior_config_matches: bool,
    old_flags: dict[str, int],
    curr_facts: Mapping[str, FileFacts],
    base_facts: Mapping[str, FileFacts],
) -> bool:
    """Return True only when all 6 soundness conditions hold for skipping reverse consumers."""
    if deleted or not changed or len(changed) > 50 or not prior_config_matches:
        return False
    for f in changed:
        if f not in base_facts or is_special_file(f):
            return False
        if old_flags.get(f, 0) & (FLAG_SYS_PATH | FLAG_REEXPORT):
            return False
        cf = curr_facts[f]
        if compute_facts_flags(f, cf) & (FLAG_SYS_PATH | FLAG_REEXPORT):
            return False
        if cf.parse_status != "ok" or base_facts[f].parse_status != "ok":
            return False
        if semantic_contract_fingerprint(cf) != semantic_contract_fingerprint(base_facts[f]):
            return False
    return True
