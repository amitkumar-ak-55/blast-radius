"""Cross-file resolution for Next.js App Router, JSX props, API wrappers, mocks, and boundaries."""

from __future__ import annotations

import posixpath
import re
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from blastradius.extractors.models import ComponentPropSpec, NextRewrite
from blastradius.extractors.nextjs_helpers import (
    _apply_rewrites_with_rules,
    _join_http_url,
    _resolve_const_value,
    load_contained_next_rewrites,
)
from blastradius.extractors.nextjs_server_actions import resolve_server_actions
from blastradius.http_wrapper_trace import TracedHttpCall, trace_http_wrapper_calls
from blastradius.indexer import ContractEndpoint, FileFacts, module_path_for_file
from blastradius.service_ownership import (
    _config_rel_dirs,
    _find_app_configs,
    _infer_proxy_app_roots,
    _match_enclosing_dir,
)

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
    component_props_by_file: dict[tuple[str, str], ComponentPropSpec] = field(default_factory=dict)
    suppressed_client_sites: frozenset[tuple[str, int]] = frozenset()
    client_rewrite_evidence: dict[tuple[str, int, str, str], dict[str, object]] = field(
        default_factory=dict
    )
    traced_http_calls: tuple[TracedHttpCall, ...] = ()


def resolve_nextjs_react(
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
    resolve_symbol: SymbolResolver,
    resolve_ts_file: TsFileResolver,
    repo_root: Path | None = None,
    *,
    source_overrides: dict[str, bytes] | None = None,
    only_http_trace: bool = False,
    trace_files: set[str] | None = None,
    known_config_files: Iterable[str] | None = None,
) -> NextJsResolution:
    """Resolve Next.js App Router links, JSX props, API wrappers, mocks, and boundaries."""
    from blastradius.resolver import ResolvedEdge

    edges: list[ResolvedEdge] = []
    jsx_prop_slots: dict[str, str] = {}
    component_props: dict[str, ComponentPropSpec] = {}
    component_props_by_file: dict[tuple[str, str], ComponentPropSpec] = {}
    extra_client_endpoints: list[ContractEndpoint] = []

    repo_root_resolved = repo_root.resolve() if repo_root is not None else None
    if repo_root_resolved is not None:
        if known_config_files is not None:
            app_cfg_names = {
                "package.json",
                "next.config.js",
                "next.config.mjs",
                "next.config.cjs",
                "next.config.ts",
                "vite.config.js",
                "vite.config.mjs",
                "vite.config.cjs",
                "vite.config.ts",
            }
            config_files = [
                repo_root_resolved / rel
                for rel in sorted(known_config_files)
                if rel.rsplit("/", 1)[-1] in app_cfg_names
                and (repo_root_resolved / rel).is_file()
            ]
        else:
            config_files = _find_app_configs(repo_root_resolved)
    else:
        config_files = []
    cfg_dirs = _config_rel_dirs(config_files, repo_root_resolved) if repo_root_resolved else []
    inferred_roots = _infer_proxy_app_roots(file_facts, cfg_dirs)
    all_cfg_dirs = sorted(
        set(cfg_dirs) | set(inferred_roots),
        key=lambda d: (-d.count("/") - 1 if d != "." else 0, d),
    )

    def _frontend_root(posix_file: str) -> str | None:
        return _match_enclosing_dir(posix_file, all_cfg_dirs)

    frontend_root_of_file: dict[str, str] = {}
    for posix_file in file_facts:
        if posix_file.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
            root = _frontend_root(posix_file)
            if root is not None:
                frontend_root_of_file[posix_file] = root

    # Rewrites are scoped to the frontend app (next.config.* / proxy route) that defines them.
    # Never pool rewrites globally across two separate frontend apps.
    rewrites_by_frontend: dict[str, list[NextRewrite]] = {}
    seen_rewrite_files: set[str] = set()
    for posix_file, facts in sorted(file_facts.items()):
        for spec in facts.component_props:
            component_props[spec.component_symbol] = spec
            component_props_by_file[(posix_file, spec.component_symbol)] = spec
        frontend_root = frontend_root_of_file.get(posix_file)
        if facts.next_rewrites:
            seen_rewrite_files.add(posix_file)
        for rewrite in facts.next_rewrites:
            if frontend_root is None:
                continue
            rewrites_by_frontend.setdefault(frontend_root, []).append(rewrite)
    if repo_root_resolved is not None:
        for cfg in config_files:
            if not cfg.name.startswith("next.config."):
                continue
            try:
                rel_cfg = cfg.relative_to(repo_root_resolved).as_posix()
            except ValueError:
                continue
            if rel_cfg in seen_rewrite_files:
                continue
            frontend_root = _match_enclosing_dir(rel_cfg, all_cfg_dirs)
            if frontend_root is None:
                continue
            for rewrite in load_contained_next_rewrites(repo_root_resolved, cfg):
                rewrites_by_frontend.setdefault(frontend_root, []).append(rewrite)

    violations: list[BoundaryViolation] = []
    if not only_http_trace:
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
                if (comp_file, comp_qn) in component_props_by_file or comp_qn in component_props:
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

        # 3. 'use client' -> server-only boundary check over TS import + re-export graph
        ts_import_graph: dict[str, list[str]] = {}
        for posix_file, facts in sorted(file_facts.items()):
            if facts.language != "typescript":
                continue
            targets: list[str] = []
            for imp in (*facts.imports, *facts.reexports):
                tgt = resolve_ts_file(posix_file, imp.module)
                if tgt is not None and tgt not in targets:
                    targets.append(tgt)
            ts_import_graph[posix_file] = targets

        for posix_file, facts in sorted(file_facts.items()):
            has_inline_action = any(
                d.kind == "inline_action" for d in facts.server_action_defs
            )
            if facts.is_client_component and (facts.has_use_server or has_inline_action):
                violations.append(
                    BoundaryViolation(
                        client_file=posix_file,
                        server_file=posix_file,
                        import_chain=(posix_file,),
                        reason=(
                            "Client component cannot contain top-level or inline "
                            "'use server' directives"
                        ),
                    )
                )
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
                    # A 'use server' module is the legal action boundary: importing
                    # Server Actions from it is allowed, and its own server-only
                    # imports must not be charged to the client.
                    if (
                        nxt_facts is not None
                        and nxt_facts.has_use_server
                        and not nxt_facts.is_client_component
                    ):
                        continue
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

    suppressed_client_sites: set[tuple[str, int]] = set()
    client_rewrite_evidence: dict[tuple[str, int, str, str], dict[str, object]] = {}

    def _add_rewritten_candidates(
        orig_path: str,
        method: str,
        symbol: str,
        posix_file: str,
        line: int,
        scoped_rewrites: list[NextRewrite],
    ) -> None:
        rw_pairs = _apply_rewrites_with_rules(orig_path, scoped_rewrites)
        seen_paths: set[str] = set()
        for cand_path, rw in [(orig_path, None), *rw_pairs]:
            if cand_path in seen_paths:
                continue
            seen_paths.add(cand_path)
            extra_client_endpoints.append(
                ContractEndpoint(
                    protocol="http",
                    role="client",
                    method=method,
                    path=cand_path,
                    symbol=symbol,
                    file=posix_file,
                    line=line,
                )
            )
            if rw is not None:
                client_rewrite_evidence[(posix_file, line, method.upper(), cand_path)] = {
                    "config_file": rw.file,
                    "config_line": rw.line,
                    "destination": rw.destination,
                    "original_path": orig_path,
                    "source": rw.source,
                }

    for posix_file, facts in sorted(file_facts.items()):
        if trace_files is not None and posix_file not in trace_files:
            continue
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
            frontend_root = frontend_root_of_file.get(posix_file)
            scoped_rewrites: list[NextRewrite] = list(
                rewrites_by_frontend.get(frontend_root, ())
            ) if frontend_root is not None else []
            _add_rewritten_candidates(
                joined, call.method, sym_qn, posix_file, call.line, scoped_rewrites
            )

    # 4b. Bounded adapter -> transport -> fetch HTTP wrapper tracing (run before 4a
    # so resolved direct fetch calls supersede raw template-literal endpoints).
    traced_calls = tuple(
        trace_http_wrapper_calls(
            file_facts,
            resolve_ts_file,
            repo_root=repo_root_resolved,
            source_overrides=source_overrides,
            trace_files=trace_files,
        )
    )
    traced_fetch_counts: Counter[tuple[str, int, str]] = Counter()
    for traced in traced_calls:
        if traced.receiver == "fetch" and traced.status == "indeterminate":
            suppressed_client_sites.add((traced.file, traced.line))
            continue
        if traced.status != "resolved" or not traced.path.startswith("/"):
            continue
        if traced.receiver == "fetch":
            norm_tr = traced.path.split("?", 1)[0].rstrip("/") or "/"
            traced_fetch_counts[(traced.file, traced.line, norm_tr)] += 1
        f_root = frontend_root_of_file.get(traced.file)
        w_rewrites: list[NextRewrite] = (
            list(rewrites_by_frontend.get(f_root, ())) if f_root is not None else []
        )
        _add_rewritten_candidates(
            traced.path, traced.method, traced.symbol, traced.file, traced.line, w_rewrites
        )

    # Also rewrite plain fetch() client endpoints when next.config rewrites match.
    # Rewrites are scoped to the frontend app that defines them.
    for _posix_file, facts in sorted(file_facts.items()):
        if trace_files is not None and _posix_file not in trace_files:
            continue
        frontend_root = frontend_root_of_file.get(_posix_file)
        fetch_scoped_rewrites: list[NextRewrite] = list(
            rewrites_by_frontend.get(frontend_root, ())
        ) if frontend_root is not None else []
        if not fetch_scoped_rewrites:
            continue
        for ep in facts.contract_endpoints:
            if ep.role == "client":
                norm_ep = re.sub(
                    r"\$\{[^}]+\}", "{param}", ep.path.split("?", 1)[0].rstrip("/") or "/"
                )
                fkey = (ep.file, ep.line, norm_ep)
                if traced_fetch_counts.get(fkey, 0) > 0:
                    traced_fetch_counts[fkey] -= 1
                    continue
                rw_pairs = _apply_rewrites_with_rules(ep.path, fetch_scoped_rewrites)
                if rw_pairs:
                    _add_rewritten_candidates(
                        ep.path, ep.method, ep.symbol, ep.file, ep.line, fetch_scoped_rewrites
                    )

    if not only_http_trace:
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
        sa_res = resolve_server_actions(file_facts, resolve_symbol, resolve_ts_file)
        edges.extend(sa_res.edges)
        extra_client_endpoints.extend(sa_res.extra_client_endpoints)
        extra_client_endpoints.extend(sa_res.server_endpoints)
    return NextJsResolution(
        edges=tuple(edges),
        jsx_prop_slots=jsx_prop_slots,
        component_props=component_props,
        extra_client_endpoints=tuple(extra_client_endpoints),
        boundary_violations=tuple(violations),
        component_props_by_file=component_props_by_file,
        suppressed_client_sites=frozenset(suppressed_client_sites),
        client_rewrite_evidence=client_rewrite_evidence,
        traced_http_calls=traced_calls,
    )
