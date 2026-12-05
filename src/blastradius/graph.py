"""NetworkX directed graph wrapping resolved edges for blast-radius queries."""

from __future__ import annotations

from collections import deque
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import networkx as nx

from blastradius.indexer import module_path_for_file

if TYPE_CHECKING:
    from blastradius.extractors.db_resolver import DbContractRecord
    from blastradius.extractors.models import (
        ComponentPropSpec,
        PydanticModelInfo,
        StructuredTypeInfo,
    )
    from blastradius.extractors.nextjs_resolver import BoundaryViolation
    from blastradius.indexer import ContractEndpoint, EnvKeyRef, FileFacts, StateAccess
    from blastradius.resolver import ResolutionResult, ResolvedEdge

CONFIDENCE_ORDER: dict[str, int] = {
    "direct": 0,
    "via-import": 1,
    "name-match-only": 2,
}
_TRAVERSAL_EDGE_TYPES: frozenset[str] = frozenset({
    "call",
    "import",
    "inheritance",
    "type_ref",
    "depends_inject",
    "api_contract",
    "pydantic_field",
    "jsx_prop",
    "db_contract",
    "structured_use",
    "server_action",
})
_TRANSPARENT_EDGE_TYPES: frozenset[str] = frozenset({
    "re_export",
    "depends_factory",
    "jsx_prop_slot",
    "db_contract_slot",
})
_MAX_TRANSPARENT_HOPS = 6


@dataclass(frozen=True)
class TraversalRecord:
    """Exact winning path metrics for a single traversed dependency node."""

    depth: int
    confidence: str
    edge_type: str
    callsite_file: str
    callsite_line: int


@dataclass
class CallerInfo:
    """A single caller/reference site of a symbol."""

    file: str
    line: int
    enclosing_function: str | None
    confidence: str
    snippet: str = ""
    target: str = ""


@dataclass
class AffectedInfo:
    """A symbol affected by a change, found via reverse BFS."""

    file: str
    function: str | None
    qualified_name: str
    line: int
    depth: int
    confidence: str
    best_depth: int = 1
    edge_type: str = ""
    callsite_file: str = ""
    callsite_line: int = 0
    is_mock: bool = False


@dataclass
class NodeInfo:
    """Metadata about a definition node in the graph."""

    name: str  # qualified name
    short_name: str  # bare name
    file: str
    line_start: int
    line_end: int
    kind: str
    signature: str
    docstring: str
    decorators: list[str]
    parameter_annotations: dict[str, str]
    return_annotation: str
    base_classes: list[str]


@dataclass
class TestFileInfo:
    """A test file referencing one or more affected symbols."""

    file: str
    references: list[str]
    confidence: str
    source: str = "static_graph"


@dataclass
class ContractMatch:
    """A hidden coupling contract linking two or more repository sites."""

    kind: str  # "shared_env" | "shared_state" | "api_contract"
    name: str  # env key, state symbol, or "METHOD /path"
    confidence: str  # "direct" | "name-match-only"
    sites: list[dict[str, Any]]  # sorted [{"file", "line", "role", "symbol"}]


_PATH_PARAM_RE = re.compile(r"(?:\$\{[^}]+\}|\{[^}]+\}|:[A-Za-z_][A-Za-z0-9_]*)")


def _normalize_contract_path(path: str) -> tuple[str, bool]:
    """Normalize dynamic URL path segments to '{param}' and report if parameterized."""
    norm = _PATH_PARAM_RE.sub("{param}", path.strip())
    if norm != "/" and norm.endswith("/"):
        norm = norm[:-1]
    return norm, "{param}" in norm


def is_test_file(posix_path: str) -> bool:
    """Return True if a POSIX relative path follows Python or TS/JS test conventions."""
    parts = posix_path.split("/")
    filename = parts[-1]
    if any(seg in ("tests", "test", "testing", "__tests__") for seg in parts[:-1]):
        return True
    return (
        filename.startswith("test_")
        or filename.endswith("_test.py")
        or ".test." in filename
        or ".spec." in filename
    )


def _worst_confidence(a: str, b: str) -> str:
    return a if CONFIDENCE_ORDER.get(a, 99) >= CONFIDENCE_ORDER.get(b, 99) else b


def _best_confidence(a: str, b: str) -> str:
    return a if CONFIDENCE_ORDER.get(a, 99) <= CONFIDENCE_ORDER.get(b, 99) else b


def _display_name_in_file(qname: str, posix_file: str, kind: str) -> str | None:
    """Convert a qualified name to its module-relative display name (None for modules)."""
    if kind == "module":
        return None
    mod_prefix = module_path_for_file(posix_file)
    prefix_dot = f"{mod_prefix}."
    if qname.startswith(prefix_dot):
        return qname[len(prefix_dot) :]
    return qname.rsplit(".", 1)[-1]


class BlastGraph:
    """Wraps a NetworkX MultiDiGraph built from resolved edges and file facts."""

    def __init__(
        self,
        resolution: ResolutionResult,
        file_facts: dict[str, FileFacts],
    ) -> None:
        self._graph: nx.MultiDiGraph = nx.MultiDiGraph()
        self._file_facts = file_facts
        self._reexport_aliases = resolution.reexport_aliases
        self._pydantic_models: dict[str, PydanticModelInfo] = dict(resolution.pydantic_models)
        self._structured_types: dict[str, StructuredTypeInfo] = dict(resolution.structured_types)
        self._component_props: dict[str, ComponentPropSpec] = dict(resolution.component_props)
        self._boundary_violations: tuple[BoundaryViolation, ...] = resolution.boundary_violations
        self._db_contracts: tuple[DbContractRecord, ...] = tuple(resolution.db_contracts)
        self._db_tables_by_name: dict[str, list[DbContractRecord]] = {}
        for rec in self._db_contracts:
            self._db_tables_by_name.setdefault(rec.table_name, []).append(rec)
        self._bare_name_index: dict[str, list[str]] = {}
        self._file_to_symbols: dict[str, list[str]] = {}
        self.identity_collisions: dict[str, list[str]] = {}
        self.warnings: list[str] = list(resolution.warnings)

        self._populate_nodes(file_facts, resolution.jsx_prop_slots)
        self.warnings.extend(
            f"ambiguous graph identity {qn}: declared in {', '.join(files)}; "
            f"keeping {files[0]}"
            for qn, files in sorted(self.identity_collisions.items())
        )
        self._populate_edges(resolution.edges)
        self._env_by_key: dict[str, list[EnvKeyRef]] = {}
        self._state_by_key: dict[tuple[str, str], list[StateAccess]] = {}
        self._endpoints_by_norm_path: dict[str, list[tuple[ContractEndpoint, bool]]] = {}
        self._populate_contracts(
            file_facts,
            resolution.resolved_routes,
            resolution.extra_client_endpoints,
        )

    def _add_identity_node(self, qn: str, **attrs: Any) -> None:
        """Add a node once and record when distinct files claim the same identity."""
        if qn in self._graph:
            kept_file = str(self._graph.nodes[qn].get("file", ""))
            new_file = str(attrs.get("file", ""))
            if kept_file != new_file:
                files = self.identity_collisions.setdefault(qn, [kept_file])
                if new_file not in files:
                    files.append(new_file)
            return
        self._graph.add_node(qn, **attrs)

    def _populate_nodes(
        self,
        file_facts: dict[str, FileFacts],
        jsx_prop_slots: dict[str, str] | None = None,
    ) -> None:
        """Add module nodes, definition nodes, and JSX prop slot nodes."""
        for slot_qn, slot_file in (jsx_prop_slots or {}).items():
            self._add_identity_node(
                slot_qn,
                file=slot_file,
                line_start=0,
                line_end=0,
                kind="jsx_prop_slot",
                signature=slot_qn,
                docstring="",
                decorators=[],
                parameter_annotations={},
                return_annotation="",
                base_classes=[],
            )
        for table_name in sorted(self._db_tables_by_name):
            table_node = f"TABLE:{table_name}"
            self._add_identity_node(
                table_node,
                file="",
                line_start=0,
                line_end=0,
                kind="db_table_slot",
                signature=table_node,
                docstring="",
                decorators=[],
                parameter_annotations={},
                return_annotation="",
                base_classes=[],
            )
        for posix_file, facts in sorted(file_facts.items()):
            mod_qn = module_path_for_file(posix_file)
            self._add_identity_node(
                mod_qn,
                file=posix_file,
                line_start=1,
                line_end=max(1, facts.line_count),
                kind="module",
                signature=f"module {mod_qn}",
                docstring="",
                decorators=[],
                parameter_annotations={},
                return_annotation="",
                base_classes=[],
            )

            for defn in facts.definitions:
                qn = defn.qualified_name
                self._add_identity_node(
                    qn,
                    file=defn.file,
                    line_start=defn.line_start,
                    line_end=defn.line_end,
                    kind=defn.kind,
                    signature=defn.signature,
                    docstring=defn.docstring,
                    decorators=defn.decorators,
                    parameter_annotations=defn.parameter_annotations,
                    return_annotation=defn.return_annotation,
                    base_classes=defn.base_classes,
                )
                self._bare_name_index.setdefault(defn.name, []).append(qn)
                self._file_to_symbols.setdefault(defn.file, []).append(qn)

    def _populate_edges(self, edges: list[ResolvedEdge]) -> None:
        """Add all resolved edges to the MultiDiGraph."""
        for edge in edges:
            self._graph.add_edge(
                edge.source_name,
                edge.target_name,
                edge_type=edge.edge_type,
                confidence=edge.confidence,
                source_line=edge.source_line,
                source_file=edge.source_file,
                target_file=edge.target_file,
                snippet=edge.snippet,
                is_mock=getattr(edge, "is_mock", False),
            )

    def _iter_incoming_edges(self, symbol: str) -> list[tuple[str, dict[str, Any]]]:
        """Return (predecessor, edge_attrs) pairs for all multi-edges targeting symbol."""
        results: list[tuple[str, dict[str, Any]]] = []
        for pred in self._graph.predecessors(symbol):
            edge_dict = self._graph.get_edge_data(pred, symbol) or {}
            for attrs in edge_dict.values():
                results.append((pred, attrs))
        return results

    def get_callers(self, symbol: str) -> list[CallerInfo]:
        """Return all callers/references of a definition symbol."""
        if symbol not in self._graph:
            return []

        node_kind = self._graph.nodes[symbol].get("kind", "")
        allowed_types = (
            {"call", "type_ref", "inheritance", "pydantic_field", "jsx_prop"}
            if node_kind in ("class", "interface", "type")
            else {"call", "depends_inject", "jsx_prop", "server_action"}
        )

        raw_callers: list[tuple[str, CallerInfo]] = []
        for pred, attrs in self._iter_incoming_edges(symbol):
            etype = attrs.get("edge_type", "")
            if etype not in allowed_types:
                continue
            pred_data = self._graph.nodes.get(pred, {})
            pred_kind = pred_data.get("kind", "")
            pred_file = attrs.get("source_file", pred_data.get("file", ""))
            display_fn = _display_name_in_file(pred, pred_file, pred_kind)
            raw_callers.append(
                (
                    etype,
                    CallerInfo(
                        file=pred_file,
                        line=attrs.get("source_line", pred_data.get("line_start", 0)),
                        enclosing_function=display_fn,
                        confidence=attrs.get("confidence", "name-match-only"),
                        snippet=attrs.get("snippet", ""),
                        target=symbol,
                    ),
                )
            )

        # For classes, prefer explicit call/inheritance over duplicate type_ref in same function.
        call_keys = {
            (c.file, c.enclosing_function)
            for etype, c in raw_callers
            if etype in ("call", "inheritance", "depends_inject")
        }
        deduped: list[CallerInfo] = []
        seen_site: set[tuple[str, str | None, int]] = set()
        for etype, c in raw_callers:
            if (
                etype in ("type_ref", "pydantic_field", "jsx_prop")
                and (c.file, c.enclosing_function) in call_keys
            ):
                continue
            site_key = (c.file, c.enclosing_function, c.line)
            if site_key in seen_site:
                continue
            seen_site.add(site_key)
            deduped.append(c)

        deduped.sort(
            key=lambda c: (
                CONFIDENCE_ORDER.get(c.confidence, 99),
                c.file,
                c.line,
                c.enclosing_function or "",
                c.target,
            )
        )
        return deduped

    def get_reverse_dependencies(
        self,
        symbol: str,
        max_depth: int = 10,
        allowed_edge_types: frozenset[str] | None = None,
    ) -> list[AffectedInfo]:
        """Run Pareto-label reverse traversal over call/import/DI/contract edges."""
        if symbol not in self._graph:
            return []

        active_edge_types = (
            allowed_edge_types if allowed_edge_types is not None else _TRAVERSAL_EDGE_TYPES
        )

        labels: dict[str, list[tuple[int, int, int]]] = {symbol: [(0, 0, 0)]}
        min_depth: dict[str, int] = {}
        best_record: dict[str, TraversalRecord] = {}
        mock_nodes: set[str] = set()
        queue: deque[tuple[str, int, str, int]] = deque([(symbol, 0, "direct", 0)])

        while queue:
            current, depth, cur_conf, hops = queue.popleft()
            for pred, attrs in self._iter_incoming_edges(current):
                etype = attrs.get("edge_type", "")
                is_closure_inject = (
                    etype == "depends_inject" and ".<locals>." in current
                )
                is_transparent = etype in _TRANSPARENT_EDGE_TYPES or is_closure_inject
                if not is_transparent and etype not in active_edge_types:
                    continue
                if pred == symbol:
                    continue

                edge_conf = attrs.get("confidence", "name-match-only")
                if is_transparent:
                    # Closure DI hops keep depth+0 (but ensure >=1 so routes stay non-zero)
                    next_depth = max(1, depth) if is_closure_inject else depth
                    next_hops = hops + 1
                    if next_hops > _MAX_TRANSPARENT_HOPS:
                        continue
                    if is_closure_inject and next_depth > 1:
                        combined = _worst_confidence(cur_conf, edge_conf)
                        eff_conf = "via-import" if combined == "direct" else combined
                    else:
                        eff_conf = _worst_confidence(cur_conf, edge_conf)
                else:
                    next_depth = depth + 1
                    next_hops = hops
                    if next_depth > max_depth:
                        continue
                    if next_depth == 1:
                        raw_eff = (
                            "via-import"
                            if etype == "import" and edge_conf == "direct"
                            else edge_conf
                        )
                        eff_conf = _worst_confidence(cur_conf, raw_eff)
                    else:
                        combined = _worst_confidence(cur_conf, edge_conf)
                        eff_conf = "via-import" if combined == "direct" else combined

                pred_data = self._graph.nodes.get(pred, {})
                callsite_file = str(attrs.get("source_file") or pred_data.get("file", ""))
                callsite_line = int(attrs.get("source_line") or pred_data.get("line_start", 0))
                if bool(attrs.get("is_mock", False)):
                    mock_nodes.add(pred)

                prev_min = min_depth.get(pred)
                min_depth[pred] = next_depth if prev_min is None else min(prev_min, next_depth)

                candidate = TraversalRecord(
                    depth=next_depth,
                    confidence=eff_conf,
                    edge_type=etype,
                    callsite_file=callsite_file,
                    callsite_line=callsite_line,
                )
                cand_key = (
                    CONFIDENCE_ORDER.get(candidate.confidence, 99),
                    candidate.depth,
                    candidate.callsite_file,
                    candidate.callsite_line,
                    candidate.edge_type,
                )
                prev_rec = best_record.get(pred)
                if prev_rec is None:
                    best_record[pred] = candidate
                else:
                    prev_key = (
                        CONFIDENCE_ORDER.get(prev_rec.confidence, 99),
                        prev_rec.depth,
                        prev_rec.callsite_file,
                        prev_rec.callsite_line,
                        prev_rec.edge_type,
                    )
                    if cand_key < prev_key:
                        best_record[pred] = candidate

                eff_rank = CONFIDENCE_ORDER.get(eff_conf, 99)
                existing_labels = labels.get(pred, [])
                if any(
                    d <= next_depth and r <= eff_rank and h <= next_hops
                    for d, r, h in existing_labels
                ):
                    continue
                kept = [
                    (d, r, h)
                    for d, r, h in existing_labels
                    if not (next_depth <= d and eff_rank <= r and next_hops <= h)
                ]
                kept.append((next_depth, eff_rank, next_hops))
                labels[pred] = kept
                if is_transparent:
                    queue.appendleft((pred, next_depth, eff_conf, next_hops))
                else:
                    queue.append((pred, next_depth, eff_conf, next_hops))

        best_record.pop(symbol, None)
        min_depth.pop(symbol, None)

        affected_by_file_has_defs = {
            self._graph.nodes[node].get("file", "")
            for node in best_record
            if self._graph.nodes.get(node, {}).get("kind", "")
            not in ("module", "jsx_prop_slot", "pydantic_field_slot", "db_table_slot")
        }

        result: list[AffectedInfo] = []
        for node, rec in best_record.items():
            node_data = self._graph.nodes.get(node, {})
            kind = node_data.get("kind", "")
            if kind in ("jsx_prop_slot", "pydantic_field_slot"):
                continue
            file_path = node_data.get("file", "")
            if not file_path:
                continue
            # Suppress redundant pure-import module entries when file defs are listed.
            if kind == "module" and file_path in affected_by_file_has_defs:
                continue
            display_fn = _display_name_in_file(node, file_path, kind)
            mdepth = max(1, min_depth.get(node, rec.depth))
            result.append(
                AffectedInfo(
                    file=file_path,
                    function=display_fn,
                    qualified_name=node,
                    line=node_data.get("line_start", 0),
                    depth=mdepth,
                    confidence=rec.confidence,
                    best_depth=max(1, rec.depth),
                    edge_type=rec.edge_type,
                    callsite_file=rec.callsite_file,
                    callsite_line=rec.callsite_line,
                    is_mock=(node in mock_nodes),
                )
            )

        result.sort(
            key=lambda a: (
                CONFIDENCE_ORDER.get(a.confidence, 99),
                a.file,
                a.line,
                a.function or "",
                a.qualified_name,
            )
        )
        return result

    def find_definitions(self, name: str) -> list[NodeInfo]:
        """Look up definition nodes by qualified name, re-export alias, suffix, or bare name."""
        candidates: list[str] = []

        canonical = self._reexport_aliases.get(name, name)
        if canonical in self._graph and self._graph.nodes[canonical].get("kind") != "module":
            candidates.append(canonical)
        elif "." in name:
            # Handle re-exported Class.method (e.g. models.User.save -> models.user.User.save)
            parts = name.split(".")
            for i in range(len(parts) - 1, 0, -1):
                prefix = ".".join(parts[:i])
                if prefix in self._reexport_aliases:
                    remapped = f"{self._reexport_aliases[prefix]}.{'.'.join(parts[i:])}"
                    if remapped in self._graph:
                        candidates.append(remapped)

            if not candidates:
                suffix = f".{name}"
                for qn, data in self._graph.nodes(data=True):
                    if data.get("kind") != "module" and qn.endswith(suffix):
                        candidates.append(qn)
        else:
            candidates.extend(self._bare_name_index.get(name, []))

        result: list[NodeInfo] = []
        seen: set[str] = set()
        for qn in candidates:
            if qn in seen or qn not in self._graph:
                continue
            seen.add(qn)
            data = self._graph.nodes[qn]
            if data.get("kind") == "module":
                continue
            result.append(
                NodeInfo(
                    name=qn,
                    short_name=qn.rsplit(".", 1)[-1],
                    file=data.get("file", ""),
                    line_start=data.get("line_start", 0),
                    line_end=data.get("line_end", 0),
                    kind=data.get("kind", ""),
                    signature=data.get("signature", ""),
                    docstring=data.get("docstring", ""),
                    decorators=list(data.get("decorators", [])),
                    parameter_annotations=dict(data.get("parameter_annotations", {})),
                    return_annotation=data.get("return_annotation", ""),
                    base_classes=list(data.get("base_classes", [])),
                )
            )

        result.sort(key=lambda n: (n.file, n.line_start, n.name))
        return result

    def find_test_files(
        self,
        source_symbols: list[str],
        affected_entries: list[AffectedInfo],
    ) -> list[TestFileInfo]:
        """Find test files connected via graph edges to source or affected symbols."""
        source_set = set(source_symbols)
        affected_map = {a.qualified_name: a.confidence for a in affected_entries}
        target_set = source_set | set(affected_map.keys())

        file_refs: dict[str, set[str]] = {}
        file_conf: dict[str, str] = {}

        for target in target_set:
            if target not in self._graph:
                continue
            is_source = target in source_set
            target_short = target.rsplit(".", 1)[-1]

            for pred, attrs in self._iter_incoming_edges(target):
                pred_data = self._graph.nodes.get(pred, {})
                pred_file = attrs.get("source_file", pred_data.get("file", ""))
                if not pred_file or not is_test_file(pred_file):
                    continue

                edge_conf = attrs.get("confidence", "name-match-only")
                if is_source:
                    conf = edge_conf
                else:
                    combined = _worst_confidence(affected_map[target], edge_conf)
                    conf = "via-import" if combined == "direct" else combined

                file_refs.setdefault(pred_file, set()).add(target_short)
                prev = file_conf.get(pred_file)
                file_conf[pred_file] = _best_confidence(prev, conf) if prev else conf

        # Also catch test entries directly in affected_entries (e.g. transitive test callers)
        for a in affected_entries:
            if is_test_file(a.file):
                # Reference the source symbol or called target recorded above
                if a.file not in file_refs:
                    file_refs[a.file] = set()
                if source_symbols and not file_refs[a.file]:
                    file_refs[a.file].add(source_symbols[0].rsplit(".", 1)[-1])
                prev = file_conf.get(a.file)
                file_conf[a.file] = _best_confidence(prev, a.confidence) if prev else a.confidence

        results = [
            TestFileInfo(
                file=fpath,
                references=sorted(refs),
                confidence=file_conf[fpath],
            )
            for fpath, refs in file_refs.items()
        ]
        results.sort(key=lambda t: (CONFIDENCE_ORDER.get(t.confidence, 99), t.file))
        return results

    @staticmethod
    def _build_contract_site(
        posix_file: str,
        line: int,
        role: str,
        enclosing_function: str,
    ) -> dict[str, Any]:
        symbol = (
            f"{module_path_for_file(posix_file)}.{enclosing_function}"
            if enclosing_function
            else module_path_for_file(posix_file)
        )
        return {
            "file": posix_file,
            "line": line,
            "role": role,
            "symbol": symbol,
        }

    def _populate_contracts(
        self,
        file_facts: dict[str, FileFacts],
        resolved_routes: dict[tuple[str, int, str], list[ContractEndpoint]] | None = None,
        extra_client_endpoints: tuple[ContractEndpoint, ...] = (),
    ) -> None:
        """Index env keys, mutable module globals, HTTP/RPC endpoints, and api_contract edges."""
        top_assigns: dict[str, set[str]] = {
            posix_file: {a.name for a in facts.assignments}
            for posix_file, facts in file_facts.items()
        }
        mod_to_file: dict[str, str] = {
            module_path_for_file(posix_file): posix_file
            for posix_file in file_facts
        }
        route_map = resolved_routes or {}
        client_override_keys = {(ep.file, ep.line, ep.symbol) for ep in extra_client_endpoints}
        seen_route_keys: set[tuple[str, int, str]] = set()

        for posix_file, facts in file_facts.items():
            for env_ref in facts.env_refs:
                self._env_by_key.setdefault(env_ref.key, []).append(env_ref)

            for sa in facts.state_accesses:
                decl_file = posix_file if sa.symbol_name in top_assigns.get(posix_file, ()) else ""
                if not decl_file:
                    for imp in facts.imports:
                        mod_key = imp.module.lstrip("./").replace("/", ".")
                        candidate = mod_to_file.get(imp.module) or mod_to_file.get(mod_key, "")
                        if not candidate:
                            continue
                        for orig, alias in imp.names:
                            local = alias or orig
                            if local == sa.symbol_name and orig in top_assigns.get(candidate, ()):
                                decl_file = candidate
                                break
                        if decl_file:
                            break
                self._state_by_key.setdefault((decl_file, sa.symbol_name), []).append(sa)

            for ep in facts.contract_endpoints:
                rkey = (ep.file, ep.line, ep.symbol)
                if ep.role == "client" and ep.protocol == "http" and rkey in client_override_keys:
                    continue
                if ep.role == "server" and ep.protocol == "http" and rkey in route_map:
                    if rkey in seen_route_keys:
                        continue
                    seen_route_keys.add(rkey)
                    for resolved_ep in route_map[rkey]:
                        norm_path, is_param = _normalize_contract_path(resolved_ep.path)
                        self._endpoints_by_norm_path.setdefault(norm_path, []).append(
                            (resolved_ep, is_param)
                        )
                    continue
                norm_path, is_param = _normalize_contract_path(ep.path)
                self._endpoints_by_norm_path.setdefault(norm_path, []).append((ep, is_param))

        for cli_ep in extra_client_endpoints:
            norm_path, is_param = _normalize_contract_path(cli_ep.path)
            self._endpoints_by_norm_path.setdefault(norm_path, []).append((cli_ep, is_param))

        # Emit any remaining resolved_routes not produced by indexer (e.g. @router.get("")).
        for rkey, eps in sorted(route_map.items()):
            if rkey in seen_route_keys:
                continue
            for resolved_ep in eps:
                norm_path, is_param = _normalize_contract_path(resolved_ep.path)
                self._endpoints_by_norm_path.setdefault(norm_path, []).append(
                    (resolved_ep, is_param)
                )

        # Populate directed api_contract edges from client callers to backend handlers.
        for _norm_path, ep_items in self._endpoints_by_norm_path.items():
            non_test_eps = [
                (ep, is_param) for ep, is_param in ep_items if not is_test_file(ep.file)
            ]
            servers = [(ep, is_param) for ep, is_param in non_test_eps if ep.role == "server"]
            clients = [(ep, is_param) for ep, is_param in non_test_eps if ep.role == "client"]
            if not (servers and clients):
                continue
            for cli_ep, cli_param in clients:
                for srv_ep, srv_param in servers:
                    if (
                        srv_ep.method != cli_ep.method
                        and srv_ep.method != "ANY"
                        and cli_ep.method != "ANY"
                    ):
                        continue
                    if cli_ep.symbol in self._graph and srv_ep.symbol in self._graph:
                        edge_conf = "via-import" if (cli_param or srv_param) else "direct"
                        self._graph.add_edge(
                            cli_ep.symbol,
                            srv_ep.symbol,
                            edge_type="api_contract",
                            confidence=edge_conf,
                            source_line=cli_ep.line,
                            source_file=cli_ep.file,
                            target_file=srv_ep.file,
                            snippet="",
                            is_mock=False,
                        )

    def get_hidden_contracts(
        self,
        scope: str = "repo",
        filepath: str | None = None,
    ) -> list[ContractMatch]:
        """Return deterministic hidden contracts filtered by optional scope and filepath."""
        matches: list[ContractMatch] = []

        # 1. Shared env/config keys
        for key, refs in self._env_by_key.items():
            non_test_env = [r for r in refs if not is_test_file(r.file)]
            if not non_test_env:
                continue
            distinct_files = {r.file for r in non_test_env}
            distinct_funcs = {(r.file, r.enclosing_function) for r in non_test_env}
            has_write = any(r.access_kind == "write" for r in non_test_env)
            if len(distinct_files) < 2 and not (has_write and len(distinct_funcs) >= 2):
                continue
            sites = sorted(
                (
                    self._build_contract_site(r.file, r.line, r.access_kind, r.enclosing_function)
                    for r in non_test_env
                ),
                key=lambda s: (s["file"], s["line"], s["role"], s["symbol"]),
            )
            matches.append(
                ContractMatch(
                    kind="shared_env",
                    name=key,
                    confidence="direct",
                    sites=sites,
                )
            )

        # 2. Shared mutable module state
        for (decl_file, sym_name), accesses in self._state_by_key.items():
            non_test_state = [a for a in accesses if not is_test_file(a.file)]
            if not non_test_state:
                continue
            distinct_funcs = {(a.file, a.enclosing_function) for a in non_test_state}
            if len(distinct_funcs) < 2 and not any(
                a.access_kind == "mutated_global" for a in non_test_state
            ):
                continue
            conf = "direct" if decl_file else "name-match-only"
            sites = sorted(
                (
                    self._build_contract_site(a.file, a.line, a.access_kind, a.enclosing_function)
                    for a in non_test_state
                ),
                key=lambda s: (s["file"], s["line"], s["role"], s["symbol"]),
            )
            label = f"{module_path_for_file(decl_file)}.{sym_name}" if decl_file else sym_name
            matches.append(
                ContractMatch(
                    kind="shared_state",
                    name=label,
                    confidence=conf,
                    sites=sites,
                )
            )

        # 3. API / RPC endpoint contracts
        for norm_path, ep_items in self._endpoints_by_norm_path.items():
            non_test_eps = [(ep, p) for ep, p in ep_items if not is_test_file(ep.file)]
            servers = [ep for ep, _ in non_test_eps if ep.role == "server"]
            clients = [ep for ep, _ in non_test_eps if ep.role == "client"]
            if not ((servers and clients) or len(servers) >= 2):
                continue
            any_param = any(p for _, p in non_test_eps)
            srv_methods = {ep.method for ep in servers}
            cli_methods = {ep.method for ep in clients}
            methods_match = bool(
                not clients
                or "ANY" in srv_methods
                or "ANY" in cli_methods
                or (srv_methods & cli_methods)
            )
            conf = "direct" if (not any_param and methods_match) else "name-match-only"
            method_label = sorted(srv_methods)[0] if len(srv_methods) == 1 else "ANY"
            sites = sorted(
                (
                    {
                        "file": ep.file,
                        "line": ep.line,
                        "role": f"{ep.role}:{ep.method}",
                        "symbol": ep.symbol,
                    }
                    for ep, _ in non_test_eps
                ),
                key=lambda s: (s["file"], s["line"], s["role"], s["symbol"]),
            )
            matches.append(
                ContractMatch(
                    kind="api_contract",
                    name=f"{method_label} {norm_path}",
                    confidence=conf,
                    sites=sites,
                )
            )

        # 4. Shared database tables (db_table contracts)
        for table_name in sorted(self._db_tables_by_name):
            recs = self._db_tables_by_name[table_name]
            non_test_recs = [r for r in recs if not is_test_file(r.file)]
            if not non_test_recs:
                continue
            distinct_files = {r.file for r in non_test_recs}
            if len(distinct_files) < 2:
                continue
            conf = "direct"
            for r in non_test_recs:
                conf = _worst_confidence(conf, r.confidence)
            sites = sorted(
                (
                    {
                        "file": r.file,
                        "line": r.line,
                        "role": r.role,
                        "symbol": r.symbol,
                    }
                    for r in non_test_recs
                ),
                key=lambda s: (s["file"], s["line"], s["role"], s["symbol"]),
            )
            matches.append(
                ContractMatch(
                    kind="db_table",
                    name=table_name,
                    confidence=conf,
                    sites=sites,
                )
            )

        filtered: list[ContractMatch] = []
        for m in matches:
            if filepath and not any(s["file"] == filepath for s in m.sites):
                continue
            if scope != "repo" and not any(
                s["file"] == scope or s["file"].startswith(f"{scope}/")
                for s in m.sites
            ):
                continue
            filtered.append(m)

        filtered.sort(
            key=lambda m: (CONFIDENCE_ORDER.get(m.confidence, 99), m.kind, m.name)
        )
        return filtered

    def file_symbols(self, posix_file: str) -> list[str]:
        """Return qualified names of all non-module definitions in posix_file."""
        return list(self._file_to_symbols.get(posix_file, []))

    def get_node_data(self, symbol: str) -> dict[str, Any] | None:
        """Return raw node attributes, or None if not found."""
        if symbol in self._graph:
            return dict(self._graph.nodes[symbol])
        return None

    def has_module(self, posix_file: str) -> bool:
        """Return True if a module node exists for posix_file."""
        mod_qn = module_path_for_file(posix_file)
        return mod_qn in self._graph

    @property
    def node_count(self) -> int:
        return int(self._graph.number_of_nodes())

    @property
    def edge_count(self) -> int:
        return int(self._graph.number_of_edges())


def build_graph(
    resolution: ResolutionResult,
    file_facts: dict[str, FileFacts],
) -> BlastGraph:
    """Build a BlastGraph from resolution output and file facts."""
    return BlastGraph(resolution, file_facts)
