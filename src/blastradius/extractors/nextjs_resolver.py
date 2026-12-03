"""Cross-file resolution for Next.js App Router, JSX props, API wrappers, mocks, and boundaries."""

from __future__ import annotations

import posixpath
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from blastradius.extractors.models import ComponentPropSpec, NextRewrite
from blastradius.indexer import ContractEndpoint, FileFacts, module_path_for_file

if TYPE_CHECKING:
    from blastradius.resolver import ResolvedEdge

SymbolResolver = Callable[[str, str], tuple[str, str, str] | None]
TsFileResolver = Callable[[str, str], str | None]


@dataclass(frozen=True)
class BoundaryViolation:
    """A Next.js 'use client' component importing a server-only or 'use server' module."""

    client_file: str
    server_file: str
    import_chain: tuple[str, ...]
    severity: str = "high"
    reason: str = "Client component imports server-only module"


@dataclass(frozen=True)
class NextJsResolution:
    """Resolved Next.js/React edges, prop slots, client endpoints, and boundary violations."""

    edges: tuple[ResolvedEdge, ...]
    jsx_prop_slots: dict[str, str]
    component_props: dict[str, ComponentPropSpec]
    extra_client_endpoints: tuple[ContractEndpoint, ...]
    boundary_violations: tuple[BoundaryViolation, ...]


def _join_http_url(base_url: str, rel_path: str) -> str:
    """Combine an axios baseURL with a relative call path into a normalized '/' path."""
    cleaned_base = base_url.strip()
    if cleaned_base.startswith(("http://", "https://")):
        cleaned_base = urlparse(cleaned_base).path or "/"
    b = cleaned_base.strip("/")
    r = rel_path.strip("/")
    if not b and not r:
        return "/"
    if not b:
        return "/" + r
    if not r:
        return "/" + b
    return f"/{b}/{r}"


def _apply_rewrites(path: str, rewrites: list[NextRewrite]) -> list[str]:
    """Apply static next.config.* rewrite patterns to an outbound HTTP path."""
    results: list[str] = []
    for rw in rewrites:
        src = rw.source.strip()
        dst = rw.destination.strip()
        if dst.startswith(("http://", "https://")):
            dst = urlparse(dst).path or "/"
        if src == path:
            results.append(dst)
        elif ":path*" in src and ":path*" in dst:
            src_prefix = src.split(":path*", 1)[0].rstrip("/")
            dst_prefix = dst.split(":path*", 1)[0].rstrip("/")
            if path == src_prefix or path.startswith(src_prefix + "/"):
                tail = path[len(src_prefix) :]
                results.append((dst_prefix + tail) or "/")
    return results


def _resolve_const_value(
    base_url: str,
    from_file: str,
    file_facts: dict[str, FileFacts],
    resolve_ts_file: TsFileResolver,
) -> str:
    """Resolve `$ref:NAME` constants from local or imported module assignments."""
    if not base_url.startswith("$ref:"):
        return base_url
    ident = base_url[5:]
    facts = file_facts.get(from_file)
    if facts is None:
        return ""
    for imp in facts.imports:
        tgt_file = resolve_ts_file(from_file, imp.module)
        if tgt_file is None:
            continue
        for orig, alias in imp.names:
            if (alias or orig) == ident:
                tgt_facts = file_facts.get(tgt_file)
                if tgt_facts is None:
                    continue
                for assign in tgt_facts.assignments:
                    if assign.name == orig:
                        return assign.value_source.strip("'\"` ")
    return ""


def resolve_nextjs_react(
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
    resolve_symbol: SymbolResolver,
    resolve_ts_file: TsFileResolver,
) -> NextJsResolution:
    """Resolve Next.js App Router links, JSX props, API wrappers, mocks, and boundaries."""
    from blastradius.resolver import ResolvedEdge

    edges: list[ResolvedEdge] = []
    jsx_prop_slots: dict[str, str] = {}
    component_props: dict[str, ComponentPropSpec] = {}
    extra_client_endpoints: list[ContractEndpoint] = []
    all_rewrites: list[NextRewrite] = []

    for _f, facts in sorted(file_facts.items()):
        for spec in facts.component_props:
            component_props[spec.component_symbol] = spec
        all_rewrites.extend(facts.next_rewrites)

    # 1. JSX prop edges -> Component#propName (typed) or Component (untyped)
    seen_slot_edges: set[tuple[str, str]] = set()
    for posix_file, facts in sorted(file_facts.items()):
        mod_prefix = module_path_for_file(posix_file)
        for prop in facts.jsx_props:
            target = resolve_symbol(prop.component_name, posix_file)
            if target is None:
                continue
            comp_qn, comp_file, conf = target
            caller_qn = (
                f"{mod_prefix}.{prop.enclosing_function}"
                if prop.enclosing_function
                else mod_prefix
            )
            if comp_qn in component_props:
                slot_qn = f"{comp_qn}#{prop.prop_name}"
                jsx_prop_slots[slot_qn] = comp_file
                edges.append(
                    ResolvedEdge(
                        source_file=posix_file,
                        source_name=caller_qn,
                        source_line=prop.line,
                        target_file=comp_file,
                        target_name=slot_qn,
                        edge_type="jsx_prop",
                        confidence=conf,
                        snippet=prop.snippet,
                    )
                )
                if (slot_qn, comp_qn) not in seen_slot_edges:
                    seen_slot_edges.add((slot_qn, comp_qn))
                    edges.append(
                        ResolvedEdge(
                            source_file=comp_file,
                            source_name=slot_qn,
                            source_line=prop.line,
                            target_file=comp_file,
                            target_name=comp_qn,
                            edge_type="jsx_prop_slot",
                            confidence="direct",
                        )
                    )
            else:
                edges.append(
                    ResolvedEdge(
                        source_file=posix_file,
                        source_name=caller_qn,
                        source_line=prop.line,
                        target_file=comp_file,
                        target_name=comp_qn,
                        edge_type="jsx_prop",
                        confidence=conf,
                        snippet=prop.snippet,
                    )
                )

    # 2. App Router layout/middleware conventions (page -> ancestor layouts + middleware)
    layouts_by_dir: dict[str, str] = {}
    middleware_file: str | None = None
    for posix_file, facts in sorted(file_facts.items()):
        if facts.app_router_role == "layout":
            layouts_by_dir[posixpath.dirname(posix_file)] = posix_file
        elif facts.app_router_role == "middleware" and posix_file in (
            "middleware.ts",
            "middleware.js",
            "src/middleware.ts",
            "src/middleware.js",
        ):
            middleware_file = posix_file

    def _emit_app_router_links(src_file: str, tgt_file: str) -> None:
        src_mod = module_path_for_file(src_file)
        tgt_mod = module_path_for_file(tgt_file)
        src_nodes = [src_mod]
        src_facts = file_facts.get(src_file)
        if src_facts is not None:
            for d in src_facts.definitions:
                if d.qualified_name == f"{src_mod}.{d.name}" and d.name == (
                    src_facts.default_export or "default"
                ):
                    src_nodes.append(d.qualified_name)
                    break

        tgt_nodes = [tgt_mod]
        tgt_facts = file_facts.get(tgt_file)
        if tgt_facts is not None:
            for d in tgt_facts.definitions:
                if d.qualified_name == f"{tgt_mod}.{d.name}":
                    tgt_nodes.append(d.qualified_name)

        for s_node in src_nodes:
            for t_node in tgt_nodes:
                edges.append(
                    ResolvedEdge(
                        source_file=src_file,
                        source_name=s_node,
                        source_line=1,
                        target_file=tgt_file,
                        target_name=t_node,
                        edge_type="import",
                        confidence="via-import",
                    )
                )

    for posix_file, facts in sorted(file_facts.items()):
        if facts.app_router_role != "page":
            continue
        cur_dir = posixpath.dirname(posix_file)
        while cur_dir:
            if cur_dir in layouts_by_dir:
                _emit_app_router_links(posix_file, layouts_by_dir[cur_dir])
            if cur_dir in ("app", "src/app"):
                break
            parent = posixpath.dirname(cur_dir)
            if parent == cur_dir:
                break
            cur_dir = parent
        if middleware_file is not None:
            _emit_app_router_links(posix_file, middleware_file)

    # 3. 'use client' -> server-only boundary check over TS import graph
    ts_import_graph: dict[str, list[str]] = {}
    for posix_file, facts in sorted(file_facts.items()):
        if facts.language != "typescript":
            continue
        targets: list[str] = []
        for imp in facts.imports:
            tgt = resolve_ts_file(posix_file, imp.module)
            if tgt is not None and tgt not in targets:
                targets.append(tgt)
        ts_import_graph[posix_file] = targets

    violations: list[BoundaryViolation] = []
    for posix_file, facts in sorted(file_facts.items()):
        if not facts.is_client_component:
            continue
        q: deque[tuple[str, tuple[str, ...]]] = deque([(posix_file, (posix_file,))])
        visited = {posix_file}
        while q:
            cur, chain = q.popleft()
            for nxt in ts_import_graph.get(cur, []):
                if nxt in visited:
                    continue
                visited.add(nxt)
                nxt_facts = file_facts.get(nxt)
                nxt_chain = (*chain, nxt)
                if nxt_facts is not None and nxt_facts.is_server_module:
                    violations.append(
                        BoundaryViolation(
                            client_file=posix_file,
                            server_file=nxt,
                            import_chain=nxt_chain,
                        )
                    )
                else:
                    q.append((nxt, nxt_chain))

    # 4. API client wrappers (axios.create) + static next.config rewrites
    clients_by_file_var: dict[tuple[str, str], str] = {}
    default_client_by_file: dict[str, str] = {}
    for posix_file, facts in sorted(file_facts.items()):
        for cdef in facts.http_client_defs:
            resolved_base = _resolve_const_value(
                cdef.base_url, posix_file, file_facts, resolve_ts_file
            )
            if not resolved_base:
                continue
            clients_by_file_var[(posix_file, cdef.var_name)] = resolved_base
            if cdef.is_default:
                default_client_by_file[posix_file] = resolved_base

    for posix_file, facts in sorted(file_facts.items()):
        mod_prefix = module_path_for_file(posix_file)
        for call in facts.http_client_calls:
            base_url = clients_by_file_var.get((posix_file, call.receiver_var))
            if base_url is None:
                for imp in facts.imports:
                    tgt_file = resolve_ts_file(posix_file, imp.module)
                    if tgt_file is None:
                        continue
                    for orig, alias in imp.names:
                        if (alias or orig) == call.receiver_var:
                            if orig == "default":
                                base_url = default_client_by_file.get(tgt_file)
                            else:
                                base_url = clients_by_file_var.get((tgt_file, orig))
                            if base_url is not None:
                                break
                    if base_url is not None:
                        break
            if base_url is None:
                continue
            joined = _join_http_url(base_url, call.raw_path)
            sym_qn = (
                f"{mod_prefix}.{call.enclosing_function}"
                if call.enclosing_function
                else mod_prefix
            )
            candidates = [joined, *_apply_rewrites(joined, all_rewrites)]
            for cand_path in dict.fromkeys(candidates):
                extra_client_endpoints.append(
                    ContractEndpoint(
                        protocol="http",
                        role="client",
                        method=call.method,
                        path=cand_path,
                        symbol=sym_qn,
                        file=posix_file,
                        line=call.line,
                    )
                )

    # Also rewrite plain fetch() client endpoints when next.config rewrites match
    if all_rewrites:
        for _posix_file, facts in sorted(file_facts.items()):
            for ep in facts.contract_endpoints:
                if ep.role == "client":
                    for rw_path in _apply_rewrites(ep.path, all_rewrites):
                        extra_client_endpoints.append(
                            ContractEndpoint(
                                protocol=ep.protocol,
                                role="client",
                                method=ep.method,
                                path=rw_path,
                                symbol=ep.symbol,
                                file=ep.file,
                                line=ep.line,
                            )
                        )

    # 5. jest.mock / vi.mock targets -> call edges tagged is_mock=True
    for posix_file, facts in sorted(file_facts.items()):
        mod_prefix = module_path_for_file(posix_file)
        for mock in facts.mock_refs:
            tgt_file = resolve_ts_file(posix_file, mock.target_module)
            if tgt_file is None:
                continue
            caller_qn = (
                f"{mod_prefix}.{mock.enclosing_function}"
                if mock.enclosing_function
                else mod_prefix
            )
            tgt_mod = module_path_for_file(tgt_file)
            edges.append(
                ResolvedEdge(
                    source_file=posix_file,
                    source_name=caller_qn,
                    source_line=mock.line,
                    target_file=tgt_file,
                    target_name=tgt_mod,
                    edge_type="call",
                    confidence="via-import",
                    snippet=mock.snippet,
                    is_mock=True,
                )
            )
            tgt_facts = file_facts.get(tgt_file)
            if tgt_facts is not None:
                exp_set = set(tgt_facts.exported_names)
                for defn in tgt_facts.definitions:
                    if defn.qualified_name == f"{tgt_mod}.{defn.name}" and (
                        not exp_set
                        or defn.name in exp_set
                        or defn.name == tgt_facts.default_export
                    ):
                        edges.append(
                            ResolvedEdge(
                                source_file=posix_file,
                                source_name=caller_qn,
                                source_line=mock.line,
                                target_file=tgt_file,
                                target_name=defn.qualified_name,
                                edge_type="call",
                                confidence="via-import",
                                snippet=mock.snippet,
                                is_mock=True,
                            )
                        )

    violations.sort(key=lambda v: (v.client_file, v.server_file))
    return NextJsResolution(
        edges=tuple(edges),
        jsx_prop_slots=jsx_prop_slots,
        component_props=component_props,
        extra_client_endpoints=tuple(extra_client_endpoints),
        boundary_violations=tuple(violations),
    )
