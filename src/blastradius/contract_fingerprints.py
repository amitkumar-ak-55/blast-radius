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
        "component_props": [compact_dataclass(c, facts.file) for c in facts.component_props],
        "structured_types": [compact_dataclass(s, facts.file) for s in facts.structured_types],
        "pydantic_models": [compact_dataclass(p, facts.file) for p in facts.pydantic_models],
        "router_inits": [compact_dataclass(r, facts.file) for r in facts.router_inits],
        "router_mounts": [compact_dataclass(r, facts.file) for r in facts.router_mounts],
        "mount_helpers": [compact_dataclass(m, facts.file) for m in facts.mount_helpers],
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
