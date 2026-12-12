"""Cross-file resolution for FastAPI APIRouters, Depends/factories, and Pydantic models."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from blastradius.extractors.fastapi_helpers import (
    ModuleResolver as ModuleResolver,
    RouterVarIndex as RouterVarIndex,
    _join_url_paths as _join_url_paths,
    _resolve_router_ref as _resolve_router_ref,
)
from blastradius.extractors.fastapi_mount_helpers import expand_mount_helpers
from blastradius.extractors.fastapi_prefix import (
    collect_env_context,
    resolve_prefix_str,
)
from blastradius.extractors.models import DependsRef, PydanticModelInfo
from blastradius.indexer import ContractEndpoint, FileFacts, module_path_for_file

if TYPE_CHECKING:
    from blastradius.resolver import ResolvedEdge

SymbolResolver = Callable[[str, str], tuple[str, str, str] | None]

_PYDANTIC_BASES: frozenset[str] = frozenset({
    "BaseModel",
    "pydantic.BaseModel",
    "BaseSettings",
    "pydantic.BaseSettings",
    "pydantic_settings.BaseSettings",
})
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


@dataclass(frozen=True)
class FastApiResolution:
    """Resolved FastAPI/Pydantic edges and canonical prefixed route endpoints."""

    edges: tuple[ResolvedEdge, ...]
    resolved_routes: dict[tuple[str, int, str], list[ContractEndpoint]]
    pydantic_models: dict[str, PydanticModelInfo]
    pydantic_models_by_file: dict[tuple[str, str], PydanticModelInfo] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


def _identify_pydantic_models(
    file_facts: dict[str, FileFacts],
    class_bases: dict[str, list[str]],
    resolve_symbol: SymbolResolver,
) -> tuple[dict[str, PydanticModelInfo], dict[tuple[str, str], PydanticModelInfo]]:
    """Identify all classes transitively inheriting from Pydantic BaseModel/BaseSettings."""
    raw_by_file: dict[tuple[str, str], PydanticModelInfo] = {}
    bases_by_file: dict[tuple[str, str], list[str]] = {}
    for posix_file, facts in sorted(file_facts.items()):
        for defn in facts.definitions:
            if defn.kind == "class":
                bases_by_file[(posix_file, defn.qualified_name)] = defn.base_classes
        for pm in facts.pydantic_models:
            raw_by_file[(posix_file, pm.model_symbol)] = pm

    confirmed: set[tuple[str, str]] = set()
    for (posix_file, qn), bases in bases_by_file.items():
        if any(b in _PYDANTIC_BASES or b.split("[", 1)[0] in _PYDANTIC_BASES for b in bases):
            confirmed.add((posix_file, qn))

    for _ in range(6):
        added = False
        for (cfile, qn), bases in bases_by_file.items():
            if (cfile, qn) in confirmed:
                continue
            for base in bases:
                base_name = base.split("[", 1)[0].strip()
                if base_name in _PYDANTIC_BASES:
                    confirmed.add((cfile, qn))
                    added = True
                    break
                resolved = resolve_symbol(base_name, cfile)
                if resolved is not None and (resolved[1], resolved[0]) in confirmed:
                    confirmed.add((cfile, qn))
                    added = True
                    break
        if not added:
            break

    by_file = {k: raw_by_file[k] for k in sorted(confirmed) if k in raw_by_file}
    by_symbol: dict[str, PydanticModelInfo] = {sym: pm for (_f, sym), pm in by_file.items()}
    return by_symbol, by_file


def resolve_fastapi_pydantic(
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
    module_index: dict[str, str],
    class_bases: dict[str, list[str]],
    resolve_symbol: SymbolResolver,
    resolve_rel_mod: ModuleResolver,
    resolve_module: Callable[[str, str], str | None] | None = None,
) -> FastApiResolution:
    """Resolve FastAPI DI/factory edges, composed router prefixes, and Pydantic usage."""
    from blastradius.resolver import ResolvedEdge

    router_index = RouterVarIndex.build(file_facts)
    edges: list[ResolvedEdge] = []
    factory_returns_map: dict[str, list[tuple[str, str]]] = {}

    for posix_file, facts in sorted(file_facts.items()):
        for fr in facts.factory_returns:
            factory_returns_map.setdefault(fr.factory_symbol, []).append(
                (fr.returned_symbol, posix_file)
            )
            edges.append(
                ResolvedEdge(
                    source_file=posix_file,
                    source_name=fr.returned_symbol,
                    source_line=fr.line,
                    target_file=posix_file,
                    target_name=fr.factory_symbol,
                    edge_type="depends_factory",
                    confidence="direct",
                )
            )

    bare_defs_index: dict[str, list[tuple[str, str]]] = {}
    external_imported_roots: dict[str, set[str]] = {}
    for posix_file, facts in sorted(file_facts.items()):
        f_imports = import_map.get(posix_file, {})
        ext_roots: set[str] = set()
        for imp in facts.imports:
            for orig, alias in imp.names:
                local = alias or (orig if imp.is_from else orig.split(".", 1)[0])
                if local not in f_imports:
                    ext_roots.add(local)
        external_imported_roots[posix_file] = ext_roots
        for defn in facts.definitions:
            if defn.kind in ("function", "method", "class"):
                bare_defs_index.setdefault(defn.name, []).append((defn.qualified_name, posix_file))

    def _emit_depends(
        caller_file: str,
        caller_qn: str,
        dep: DependsRef,
        dep_origin_file: str,
    ) -> None:
        resolved = resolve_symbol(dep.target_expr, dep_origin_file)
        if resolved is None:
            root_ident = dep.target_expr.split(".", 1)[0]
            if (
                dep.is_factory_call
                and root_ident not in external_imported_roots.get(dep_origin_file, ())
            ):
                bare = dep.target_expr.rsplit(".", 1)[-1]
                for cand_qn, cand_file in bare_defs_index.get(bare, ()):
                    if cand_qn in factory_returns_map:
                        for closure_qn, closure_file in factory_returns_map[cand_qn]:
                            edges.append(
                                ResolvedEdge(
                                    source_file=caller_file,
                                    source_name=caller_qn,
                                    source_line=dep.line,
                                    target_file=closure_file,
                                    target_name=closure_qn,
                                    edge_type="depends_inject",
                                    confidence="name-match-only",
                                )
                            )
                    else:
                        edges.append(
                            ResolvedEdge(
                                source_file=caller_file,
                                source_name=caller_qn,
                                source_line=dep.line,
                                target_file=cand_file,
                                target_name=cand_qn,
                                edge_type="depends_inject",
                                confidence="name-match-only",
                            )
                        )
            return
        tgt_qn, tgt_file, conf = resolved
        if dep.is_factory_call and tgt_qn in factory_returns_map:
            for closure_qn, closure_file in factory_returns_map[tgt_qn]:
                edges.append(
                    ResolvedEdge(
                        source_file=caller_file,
                        source_name=caller_qn,
                        source_line=dep.line,
                        target_file=closure_file,
                        target_name=closure_qn,
                        edge_type="depends_inject",
                        confidence=conf,
                    )
                )
            return
        edges.append(
            ResolvedEdge(
                source_file=caller_file,
                source_name=caller_qn,
                source_line=dep.line,
                target_file=tgt_file,
                target_name=tgt_qn,
                edge_type="depends_inject",
                confidence=conf,
            )
        )

    for posix_file, facts in sorted(file_facts.items()):
        for dep in facts.depends_refs:
            if dep.source_kind in ("router_init", "include_router"):
                continue
            _emit_depends(posix_file, dep.caller_symbol, dep, posix_file)

    # Router prefixes and inherited dependencies across single and nested mounts.
    # Keep every mounted prefix so one router included under /v1 and /v2 exposes both.
    env_writes, env_defaults = collect_env_context(file_facts)
    mount_warnings: list[str] = []
    unresolved_routers: set[tuple[str, str]] = set()
    router_prefix: dict[tuple[str, str], set[str]] = {}
    router_deps: dict[tuple[str, str], list[tuple[str, DependsRef]]] = {}
    own_prefix: dict[tuple[str, str], set[str]] = {}
    for posix_file, facts in sorted(file_facts.items()):
        for ri in facts.router_inits:
            key = (posix_file, ri.var_name)
            router_prefix[key] = set()
            router_deps[key] = [(posix_file, d) for d in ri.dependencies]
            pref_res = resolve_prefix_str(
                ri.prefix, posix_file, file_facts, import_map, module_index,
                resolve_rel_mod, resolve_module, env_writes, env_defaults,
            )
            if pref_res is None:
                own_prefix[key] = set()
                unresolved_routers.add(key)
                mount_warnings.append(
                    f"unresolved dynamic prefix {ri.prefix[6:]!r} on router {ri.var_name}"
                )
            else:
                own_prefix[key] = {pref_res[0]}
                mount_warnings.extend(pref_res[1])

    mounted_children: list[
        tuple[tuple[str, str], tuple[str, str], str, tuple[DependsRef, ...], str]
    ] = []
    for posix_file, facts in sorted(file_facts.items()):
        for mount in facts.router_mounts:
            child_key = _resolve_router_ref(
                mount.child_expr,
                posix_file,
                file_facts,
                import_map,
                module_index,
                resolve_rel_mod,
                resolve_module=resolve_module,
                index=router_index,
            )
            if child_key is None:
                continue
            parent_key = (posix_file, mount.parent_var)
            m_res = resolve_prefix_str(
                mount.prefix, posix_file, file_facts, import_map, module_index,
                resolve_rel_mod, resolve_module, env_writes, env_defaults,
            )
            if m_res is None:
                unresolved_routers.add(child_key)
                mount_warnings.append(
                    f"unresolved dynamic prefix {mount.prefix[6:]!r} for router {mount.child_expr}"
                )
                continue
            mount_warnings.extend(m_res[1])
            mounted_children.append(
                (parent_key, child_key, m_res[0], mount.dependencies, posix_file)
            )

    helper_mounts, helper_unresolved, helper_warnings = expand_mount_helpers(
        file_facts, import_map, module_index, resolve_rel_mod, resolve_module,
        env_writes, env_defaults, router_index=router_index,
    )
    mounted_children.extend(helper_mounts)
    unresolved_routers.update(helper_unresolved)
    mount_warnings.extend(helper_warnings)

    own_deps = {k: list(v) for k, v in router_deps.items()}
    _MAX_ROUTER_PREFIXES = 32
    for _ in range(8):
        changed = False
        for parent_key, child_key, mount_prefix, mount_deps, mount_file in mounted_children:
            if parent_key in unresolved_routers or child_key in unresolved_routers:
                if child_key not in unresolved_routers:
                    unresolved_routers.add(child_key)
                    changed = True
                continue
            child_prefixes = router_prefix.setdefault(child_key, set())
            parent_prefixes = router_prefix.get(parent_key) or own_prefix.get(
                parent_key, {""}
            )
            for p_pref in sorted(parent_prefixes):
                for c_own_pref in sorted(own_prefix.get(child_key, {""})):
                    composed = _join_url_paths(p_pref, mount_prefix, c_own_pref)
                    if composed == "/" and not (p_pref or mount_prefix or c_own_pref):
                        composed = ""
                    if composed in child_prefixes:
                        continue
                    if len(child_prefixes) >= _MAX_ROUTER_PREFIXES:
                        mount_warnings.append(
                            f"router {child_key[1]} has more than {_MAX_ROUTER_PREFIXES} "
                            "mounted prefixes; some route paths are omitted"
                        )
                        continue
                    child_prefixes.add(composed)
                    changed = True
            combined_deps = (
                list(router_deps.get(parent_key, []))
                + [(mount_file, d) for d in mount_deps]
                + list(own_deps.get(child_key, []))
            )
            prev_deps = router_deps.get(child_key, [])
            if len(combined_deps) > len(prev_deps):
                router_deps[child_key] = combined_deps
                changed = True
        if not changed:
            break

    for child_key, prefixes in sorted(router_prefix.items()):
        if len(prefixes) > 1:
            mount_warnings.append(
                f"ambiguous router mount: {child_key[1]} is mounted under multiple "
                f"prefixes: {', '.join(sorted(prefixes))}"
            )

    resolved_routes: dict[tuple[str, int, str], list[ContractEndpoint]] = {}
    for posix_file, facts in sorted(file_facts.items()):
        for rd in facts.route_declarations:
            r_key = _resolve_router_ref(
                rd.router_var, posix_file, file_facts, import_map, module_index, resolve_rel_mod,
                resolve_module=resolve_module, index=router_index,
            ) or (posix_file, rd.router_var)
            rp_res = resolve_prefix_str(
                rd.raw_path, posix_file, file_facts, import_map, module_index,
                resolve_rel_mod, resolve_module, env_writes, env_defaults,
            )
            if rp_res is None or (rp_res[0] != "" and not rp_res[0].startswith("/")):
                resolved_routes.setdefault((posix_file, rd.line, rd.handler_symbol), [])
                if rd.raw_path.startswith("$expr:"):
                    mount_warnings.append(
                        f"unresolved dynamic route path {rd.raw_path[6:]!r} on {rd.handler_symbol}"
                    )
            elif r_key in unresolved_routers:
                resolved_routes.setdefault((posix_file, rd.line, rd.handler_symbol), [])
            else:
                raw_path, rp_assumps = rp_res
                mount_warnings.extend(rp_assumps)
                route_prefixes = (
                    router_prefix.get(r_key) or own_prefix.get(r_key) or {""}
                )
                for pref in sorted(route_prefixes):
                    full_path = _join_url_paths(pref, raw_path)
                    resolved_routes.setdefault(
                        (posix_file, rd.line, rd.handler_symbol), []
                    ).append(
                        ContractEndpoint(
                            protocol="http",
                            role="server",
                            method=rd.http_method,
                            path=full_path,
                            symbol=rd.handler_symbol,
                            file=posix_file,
                            line=rd.line,
                        )
                    )
            for dep_origin_file, dep in router_deps.get(r_key, []):
                _emit_depends(posix_file, rd.handler_symbol, dep, dep_origin_file)
            if rd.response_model_expr:
                for ident in _IDENT_RE.findall(rd.response_model_expr):
                    target = resolve_symbol(ident, posix_file)
                    if target is not None:
                        edges.append(
                            ResolvedEdge(
                                source_file=posix_file,
                                source_name=rd.handler_symbol,
                                source_line=rd.line,
                                target_file=target[1],
                                target_name=target[0],
                                edge_type="type_ref",
                                confidence=target[2],
                            )
                        )

    pydantic_models, pydantic_models_by_file = _identify_pydantic_models(
        file_facts, class_bases, resolve_symbol
    )
    for posix_file, facts in sorted(file_facts.items()):
        mod_prefix = module_path_for_file(posix_file)
        for acc in facts.attr_accesses:
            target = resolve_symbol(acc.receiver_type, posix_file)
            if target is None or (target[1], target[0]) not in pydantic_models_by_file:
                continue
            caller_qn = (
                f"{mod_prefix}.{acc.enclosing_function}"
                if acc.enclosing_function
                else mod_prefix
            )
            edges.append(
                ResolvedEdge(
                    source_file=posix_file,
                    source_name=caller_qn,
                    source_line=acc.line,
                    target_file=target[1],
                    target_name=target[0],
                    edge_type="pydantic_field",
                    confidence="direct",
                    snippet=acc.snippet,
                )
            )

    return FastApiResolution(
        edges=tuple(edges),
        resolved_routes=resolved_routes,
        pydantic_models=pydantic_models,
        pydantic_models_by_file=pydantic_models_by_file,
        warnings=tuple(dict.fromkeys(mount_warnings)),
    )
