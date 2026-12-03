"""Cross-file resolution for FastAPI APIRouters, Depends/factories, and Pydantic models."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from blastradius.extractors.models import DependsRef, PydanticModelInfo
from blastradius.indexer import ContractEndpoint, FileFacts, module_path_for_file

if TYPE_CHECKING:
    from blastradius.resolver import ResolvedEdge

SymbolResolver = Callable[[str, str], tuple[str, str, str] | None]
ModuleResolver = Callable[[str, str], str | None]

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


def _join_url_paths(*parts: str) -> str:
    """Join URL route prefixes cleanly into a normalized path starting with '/'."""
    cleaned = [p.strip("/") for p in parts if p and p.strip("/")]
    if not cleaned:
        return "/"
    return "/" + "/".join(cleaned)


def _resolve_router_ref(
    expr: str,
    from_file: str,
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
    module_index: dict[str, str],
    resolve_rel_mod: ModuleResolver,
) -> tuple[str, str] | None:
    """Resolve a router expression (local var, imported alias, or mod.router) to (file, var)."""
    facts = file_facts.get(from_file)
    if facts is None:
        return None
    assignments_by_file = {
        f: {a.name for a in ff.assignments} for f, ff in file_facts.items()
    }
    inits_by_file = {
        f: {ri.var_name for ri in ff.router_inits} for f, ff in file_facts.items()
    }

    def _has_var(target_file: str, var_name: str) -> bool:
        return (
            var_name in inits_by_file.get(target_file, ())
            or var_name in assignments_by_file.get(target_file, ())
        )

    if "." not in expr:
        if _has_var(from_file, expr):
            return (from_file, expr)
        fmap = import_map.get(from_file, {})
        if expr in fmap:
            tgt_qn, tgt_file = fmap[expr]
            return (tgt_file, tgt_qn.rsplit(".", 1)[-1])
        for imp in facts.imports:
            if not imp.is_from:
                continue
            res_mod = resolve_rel_mod(from_file, imp.module)
            if res_mod and res_mod in module_index:
                tgt_file = module_index[res_mod]
                for orig, alias in imp.names:
                    local = alias or orig
                    if local == expr and _has_var(tgt_file, orig):
                        return (tgt_file, orig)
        return None

    head, tail = expr.rsplit(".", 1)
    fmap = import_map.get(from_file, {})
    if head in fmap:
        _, tgt_file = fmap[head]
        if _has_var(tgt_file, tail):
            return (tgt_file, tail)
    if head in module_index:
        tgt_file = module_index[head]
        if _has_var(tgt_file, tail):
            return (tgt_file, tail)
    for imp in facts.imports:
        if not imp.is_from:
            continue
        res_mod = resolve_rel_mod(from_file, imp.module)
        if res_mod is not None:
            cand_mod = (
                f"{res_mod}.{head}"
                if res_mod and not res_mod.endswith(f".{head}")
                else (res_mod or head)
            )
            for orig, alias in imp.names:
                local = alias or orig
                if local == head:
                    sub_mod = f"{res_mod}.{orig}" if res_mod else orig
                    if sub_mod in module_index:
                        tgt_file = module_index[sub_mod]
                        if _has_var(tgt_file, tail):
                            return (tgt_file, tail)
            if cand_mod in module_index:
                tgt_file = module_index[cand_mod]
                if _has_var(tgt_file, tail):
                    return (tgt_file, tail)
        elif imp.module == ".":
            for orig, alias in imp.names:
                if (alias or orig) == head and orig in module_index:
                    tgt_file = module_index[orig]
                    if _has_var(tgt_file, tail):
                        return (tgt_file, tail)
    return None


def _identify_pydantic_models(
    file_facts: dict[str, FileFacts],
    class_bases: dict[str, list[str]],
    resolve_symbol: SymbolResolver,
) -> dict[str, PydanticModelInfo]:
    """Identify all classes transitively inheriting from Pydantic BaseModel/BaseSettings."""
    raw_models: dict[str, PydanticModelInfo] = {}
    class_files: dict[str, str] = {}
    for posix_file, facts in sorted(file_facts.items()):
        for pm in facts.pydantic_models:
            raw_models[pm.model_symbol] = pm
            class_files[pm.model_symbol] = posix_file

    confirmed: set[str] = set()
    for qn, bases in class_bases.items():
        if any(b in _PYDANTIC_BASES or b.split("[", 1)[0] in _PYDANTIC_BASES for b in bases):
            confirmed.add(qn)

    for _ in range(6):
        added = False
        for qn, bases in class_bases.items():
            if qn in confirmed:
                continue
            cfile = class_files.get(qn, "")
            for base in bases:
                base_name = base.split("[", 1)[0].strip()
                if base_name in _PYDANTIC_BASES:
                    confirmed.add(qn)
                    added = True
                    break
                if cfile:
                    resolved = resolve_symbol(base_name, cfile)
                    if resolved is not None and resolved[0] in confirmed:
                        confirmed.add(qn)
                        added = True
                        break
        if not added:
            break

    return {qn: raw_models[qn] for qn in confirmed if qn in raw_models}


def resolve_fastapi_pydantic(
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
    module_index: dict[str, str],
    class_bases: dict[str, list[str]],
    resolve_symbol: SymbolResolver,
    resolve_rel_mod: ModuleResolver,
) -> FastApiResolution:
    """Resolve FastAPI DI/factory edges, composed router prefixes, and Pydantic usage."""
    from blastradius.resolver import ResolvedEdge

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
    router_prefix: dict[tuple[str, str], str] = {}
    router_deps: dict[tuple[str, str], list[tuple[str, DependsRef]]] = {}
    for posix_file, facts in sorted(file_facts.items()):
        for ri in facts.router_inits:
            key = (posix_file, ri.var_name)
            router_prefix[key] = ri.prefix
            router_deps[key] = [(posix_file, d) for d in ri.dependencies]

    mounted_children: list[
        tuple[tuple[str, str], tuple[str, str], str, tuple[DependsRef, ...], str]
    ] = []
    for posix_file, facts in sorted(file_facts.items()):
        for mount in facts.router_mounts:
            child_key = _resolve_router_ref(
                mount.child_expr, posix_file, file_facts, import_map, module_index, resolve_rel_mod
            )
            if child_key is None:
                continue
            parent_key = (posix_file, mount.parent_var)
            mounted_children.append(
                (parent_key, child_key, mount.prefix, mount.dependencies, posix_file)
            )

    own_prefix = dict(router_prefix)
    own_deps = {k: list(v) for k, v in router_deps.items()}
    for _ in range(8):
        changed = False
        for parent_key, child_key, mount_prefix, mount_deps, mount_file in mounted_children:
            p_pref = router_prefix.get(parent_key, "")
            c_own_pref = own_prefix.get(child_key, "")
            composed = _join_url_paths(p_pref, mount_prefix, c_own_pref)
            if composed == "/" and not (p_pref or mount_prefix or c_own_pref):
                composed = ""
            if router_prefix.get(child_key, "") != composed:
                router_prefix[child_key] = composed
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

    resolved_routes: dict[tuple[str, int, str], list[ContractEndpoint]] = {}
    for posix_file, facts in sorted(file_facts.items()):
        for rd in facts.route_declarations:
            r_key = _resolve_router_ref(
                rd.router_var, posix_file, file_facts, import_map, module_index, resolve_rel_mod
            ) or (posix_file, rd.router_var)
            pref = router_prefix.get(r_key, "")
            full_path = _join_url_paths(pref, rd.raw_path)
            resolved_routes.setdefault((posix_file, rd.line, rd.handler_symbol), []).append(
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

    pydantic_models = _identify_pydantic_models(file_facts, class_bases, resolve_symbol)
    model_files = {qn: qn for qn in pydantic_models}
    for posix_file, facts in sorted(file_facts.items()):
        mod_prefix = module_path_for_file(posix_file)
        for acc in facts.attr_accesses:
            target = resolve_symbol(acc.receiver_type, posix_file)
            if target is None or target[0] not in model_files:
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
    )
