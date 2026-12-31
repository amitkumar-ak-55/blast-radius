"""NetworkX directed graph wrapping resolved edges for blast-radius queries."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from functools import lru_cache
import re
from pathlib import Path
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from blastradius.call_sites import (
    CallSiteRecord,
    merge_call_sites,
)
from blastradius.identity import DeclarationIndex, synthetic_decl_key
from blastradius.indexer import module_path_for_file
from blastradius.mounted_routes import mounted_server_endpoints
from blastradius.service_ownership import (
    FrontendCall,
    OwnershipIndex,
    build_ownership_index,
    corroborated_service_for_request,
    match_http_service_ownership,
)

if TYPE_CHECKING:
    import networkx as nx

    from blastradius.extractors.db_resolver import DbContractRecord
    from blastradius.extractors.models import (
        ComponentPropSpec,
        PydanticModelInfo,
        StructuredTypeInfo,
    )
    from blastradius.extractors.nextjs_resolver import BoundaryViolation
    from blastradius.indexer import ContractEndpoint, EnvKeyRef, FileFacts, StateAccess
    from blastradius.lazy_graph_view import IndexedSnapView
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
    target_key: str = ""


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
    key: str = ""
    sites: list[CallSiteRecord] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Restore call-site records from snapshots serialized as dictionaries."""
        normalized: list[CallSiteRecord] = []
        for site in self.sites:
            if isinstance(site, CallSiteRecord):
                normalized.append(site)
            elif isinstance(site, dict):
                normalized.append(CallSiteRecord(**site))
        self.sites = normalized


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
    key: str = ""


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


@lru_cache(maxsize=32768)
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


def _clone_affected(items: Iterable[AffectedInfo]) -> list[AffectedInfo]:
    """Return independent copies so traversal caches cannot be mutated by callers."""
    return [
        AffectedInfo(
            file=item.file,
            function=item.function,
            qualified_name=item.qualified_name,
            line=item.line,
            depth=item.depth,
            confidence=item.confidence,
            best_depth=item.best_depth,
            edge_type=item.edge_type,
            callsite_file=item.callsite_file,
            callsite_line=item.callsite_line,
            is_mock=item.is_mock,
            key=item.key,
            sites=list(item.sites),
        )
        for item in items
    ]


class BlastGraph:
    """Wraps a NetworkX MultiDiGraph built from resolved edges and file facts."""

    def __init__(
        self,
        resolution: ResolutionResult,
        file_facts: Mapping[str, FileFacts],
        repo_root: Path | None = None,
        *,
        ownership_index: OwnershipIndex | None = None,
        prebuilt_graph: dict[str, Any] | None = None,
    ) -> None:
        if prebuilt_graph is None:
            import networkx as nx

            self._nx_graph: nx.MultiDiGraph | None = nx.MultiDiGraph()
        else:
            self._nx_graph = None
        self._lazy_snap: dict[str, Any] | None = None
        self._snap_view: IndexedSnapView | None = None
        self.resolution = resolution
        self._file_facts = file_facts
        self._ownership_index: OwnershipIndex = (
            ownership_index
            if ownership_index is not None
            else build_ownership_index(file_facts, repo_root)
        )
        self._reexport_aliases = resolution.reexport_aliases
        self._lazy_pm_data: tuple[Any, Any, Any, Any] | None = getattr(
            resolution, "_lazy_pm_data", None
        )
        self._pm_cache: dict[str, PydanticModelInfo] | None = (
            None if self._lazy_pm_data is not None else dict(resolution.pydantic_models)
        )
        self._pm_by_key_cache: dict[str, PydanticModelInfo] | None = (
            None
            if self._lazy_pm_data is not None
            else dict(getattr(resolution, "pydantic_models_by_key", {}))
        )
        self._cp_cache: dict[str, ComponentPropSpec] | None = (
            None if self._lazy_pm_data is not None else dict(resolution.component_props)
        )
        self._cp_by_key_cache: dict[str, ComponentPropSpec] | None = (
            None
            if self._lazy_pm_data is not None
            else dict(getattr(resolution, "component_props_by_key", {}))
        )
        self._structured_types: dict[str, StructuredTypeInfo] = dict(resolution.structured_types)
        self._structured_types_by_key: dict[str, StructuredTypeInfo] = dict(
            getattr(resolution, "structured_types_by_key", {})
        )
        self._boundary_violations: tuple[BoundaryViolation, ...] = resolution.boundary_violations
        self._db_contracts: tuple[DbContractRecord, ...] = tuple(resolution.db_contracts)
        self._db_tables_by_name: dict[str, list[DbContractRecord]] = {}
        for rec in self._db_contracts:
            self._db_tables_by_name.setdefault(rec.table_name, []).append(rec)
        self._bare_name_index: dict[str, list[str]] = {}
        self._file_to_symbols: dict[str, list[str]] = {}
        self._display_index: dict[str, list[str]] = {}
        self._snap_indexes_built: bool = True
        self._key_to_node: dict[str, str] = {}
        self._node_to_key: dict[str, str] = {}
        self._callers_cache: dict[str, tuple[CallerInfo, ...]] = {}
        self._prediction_cache: dict[tuple[Any, ...], tuple[Any, ...]] = {}
        self._reverse_cache: dict[
            tuple[str, int, frozenset[str] | None], tuple[AffectedInfo, ...]
        ] = {}
        self._high_fan_in_cache: dict[int, list[str]] = {}
        self.warnings: list[str] = list(resolution.warnings)
        self._candidate_sources: Mapping[str, list[tuple[str, dict[str, Any]]]] = {}
        self._candidate_groups: dict[str, list[str]] = {}
        self._env_by_key: dict[str, list[EnvKeyRef]] = {}
        self._state_by_key: dict[tuple[str, str], list[StateAccess]] = {}
        self._endpoints_by_norm_path: dict[str, list[tuple[ContractEndpoint, bool]]] = {}
        self._accepted_http_contracts: dict[
            str, list[tuple[ContractEndpoint, ContractEndpoint, bool]]
        ] = {}
        self._canonical_edge_counts: dict[str, int] | None = None

        if prebuilt_graph is not None:
            from blastradius.graph_snapshot import restore_graph_from_snapshot

            restore_graph_from_snapshot(self, prebuilt_graph)
            self.warnings.extend(
                f"ambiguous graph identity {qn}: declared in {', '.join(files)}; "
                f"all declarations retained"
                for qn, files in sorted(self.identity_collisions.items())
            )
            return

        self._identity = DeclarationIndex(file_facts)
        self.identity_collisions: dict[str, list[str]] = dict(self._identity.collisions)
        self._populate_nodes(file_facts, resolution.jsx_prop_slots)
        self.warnings.extend(
            f"ambiguous graph identity {qn}: declared in {', '.join(files)}; "
            f"all declarations retained"
            for qn, files in sorted(self.identity_collisions.items())
        )
        for group, targets in resolution.candidate_targets.items():
            for name, file in targets:
                node = self._node_for_edge("", name, file)
                if node is not None:
                    self._candidate_groups.setdefault(node, []).append(group)
        self._populate_edges(resolution.edges)
        self._populate_contracts(
            file_facts,
            resolution.resolved_routes,
            resolution.extra_client_endpoints,
        )

    def _ensure_pm_loaded(self) -> None:
        if self._pm_cache is not None:
            return
        raw = self._lazy_pm_data
        if raw is None:
            self._pm_cache = {}
            self._pm_by_key_cache = {}
            self._cp_cache = {}
            self._cp_by_key_cache = {}
            return
        from blastradius.extractors.models import (
            deserialize_component_prop_spec,
            deserialize_pydantic_model,
        )

        raw_pm, raw_pm_k, raw_cp, raw_cp_k = raw
        pm = {k: deserialize_pydantic_model(v) for k, v in raw_pm.items()}
        cp = {k: deserialize_component_prop_spec(v) for k, v in raw_cp.items()}
        self._pm_cache = pm
        self._pm_by_key_cache = {
            k: pm[v] if isinstance(v, str) and v in pm else (
                pm[v["model_symbol"]] if isinstance(v, dict) and v.get("model_symbol") in pm
                else deserialize_pydantic_model(v)
            )
            for k, v in raw_pm_k.items()
        }
        self._cp_cache = cp
        self._cp_by_key_cache = {
            k: cp[v] if isinstance(v, str) and v in cp else (
                cp[v["component_symbol"]]
                if isinstance(v, dict) and v.get("component_symbol") in cp
                else deserialize_component_prop_spec(v)
            )
            for k, v in raw_cp_k.items()
        }
        self._lazy_pm_data = None

    @property
    def _pydantic_models(self) -> dict[str, PydanticModelInfo]:
        self._ensure_pm_loaded()
        assert self._pm_cache is not None
        return self._pm_cache

    @property
    def _pydantic_models_by_key(self) -> dict[str, PydanticModelInfo]:
        self._ensure_pm_loaded()
        assert self._pm_by_key_cache is not None
        return self._pm_by_key_cache

    @property
    def _component_props(self) -> dict[str, ComponentPropSpec]:
        self._ensure_pm_loaded()
        assert self._cp_cache is not None
        return self._cp_cache

    @property
    def _component_props_by_key(self) -> dict[str, ComponentPropSpec]:
        self._ensure_pm_loaded()
        assert self._cp_by_key_cache is not None
        return self._cp_by_key_cache

    @property
    def _graph(self) -> nx.MultiDiGraph:
        if self._nx_graph is None:
            import networkx as nx

            g = nx.MultiDiGraph()
            if self._lazy_snap is not None:
                from blastradius.graph_snapshot import materialize_nx_graph

                materialize_nx_graph(g, self._lazy_snap)
            self._nx_graph = g
        return self._nx_graph

    def _ensure_symbol_indexes(self) -> None:
        if not self._snap_indexes_built and self._lazy_snap is not None:
            from blastradius.graph_snapshot import populate_symbol_indexes

            populate_symbol_indexes(self)

    def _declaration_counts(
        self,
        jsx_prop_slots: dict[str, str] | None,
    ) -> dict[str, int]:
        """Count every canonical key sharing a display name, including synthetic hubs."""
        counts: dict[str, int] = {
            qname: len(keys) for qname, keys in self._identity.by_qname.items()
        }
        for slot_qn in (jsx_prop_slots or {}):
            counts[slot_qn] = counts.get(slot_qn, 0) + 1
        for table_name in self._db_tables_by_name:
            table_node = f"TABLE:{table_name}"
            counts[table_node] = counts.get(table_node, 0) + 1
        return counts

    def _node_id_for(self, qname: str, key: str) -> str:
        """Always store nodes under their collision-safe canonical declaration key."""
        del qname
        return key

    def _add_declaration_node(self, qname: str, key: str, **attrs: Any) -> str:
        """Add one canonical declaration node and index its display name."""
        node_id = self._node_id_for(qname, key)
        if node_id in self._graph:
            return node_id
        attrs["display_name"] = qname
        attrs["key"] = key
        self._graph.add_node(node_id, **attrs)
        self._key_to_node[key] = node_id
        self._node_to_key[node_id] = key
        self._display_index.setdefault(qname, []).append(node_id)
        return node_id

    def _populate_nodes(
        self,
        file_facts: Mapping[str, FileFacts],
        jsx_prop_slots: dict[str, str] | None = None,
    ) -> None:
        """Add module nodes, definition nodes, and JSX prop slot nodes."""
        self._decl_counts = self._declaration_counts(jsx_prop_slots)
        for slot_qn, slot_file in sorted((jsx_prop_slots or {}).items()):
            slot_key = synthetic_decl_key(slot_qn, slot_file)
            self._add_declaration_node(
                slot_qn,
                slot_key,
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
            table_key = synthetic_decl_key(table_node)
            self._add_declaration_node(
                table_node,
                table_key,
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
            mod_key = self._identity.module_keys[posix_file]
            self._add_declaration_node(
                mod_qn,
                mod_key,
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

            for defn, decl_key in self._identity.keys_for_file(posix_file):
                self._add_declaration_node(
                    defn.qualified_name,
                    decl_key,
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
                self._bare_name_index.setdefault(defn.name, []).append(
                    self._key_to_node[decl_key]
                )
                self._file_to_symbols.setdefault(defn.file, []).append(
                    self._key_to_node[decl_key]
                )

    def _node_for_edge(self, key: str, name: str, file: str) -> str | None:
        """Resolve an edge endpoint to a canonical node, enforcing file isolation."""
        if key and key in self._key_to_node:
            return self._key_to_node[key]
        candidates = self._display_index.get(name, [])
        if file:
            for node in candidates:
                if self._graph.nodes.get(node, {}).get("file") == file:
                    return node
            # Synthetic DB table hubs have file="" while DB edges carry source/ref file.
            for node in candidates:
                if self._graph.nodes.get(node, {}).get("kind") == "db_table_slot":
                    return node
            return None
        if candidates:
            return candidates[0]
        if name in self._graph:
            return name
        return None

    def _node_for_name_in_file(self, name: str, file: str) -> str | None:
        """Resolve a dotted name to the declaration node declared in ``file``."""
        nodes = self._resolve_symbol_nodes(name)
        for node in nodes:
            if self._graph.nodes.get(node, {}).get("file") == file:
                return node
        return nodes[0] if nodes else None

    def _populate_edges(self, edges: list[ResolvedEdge]) -> None:
        """Add all resolved edges to the MultiDiGraph."""
        for order, edge in enumerate(edges):
            source = self._node_for_edge(
                edge.source_key, edge.source_name, edge.source_file
            )
            if edge.candidate_group:
                if source is not None:
                    assert isinstance(self._candidate_sources, dict)
                    self._candidate_sources.setdefault(edge.candidate_group, []).append((source, {
                        "edge_type": "call", "confidence": "name-match-only",
                        "source_line": edge.source_line, "source_file": edge.source_file,
                        "snippet": edge.snippet, "is_mock": edge.is_mock,
                        "source_key": edge.source_key, "_order": order,
                    }))
                continue
            target = self._node_for_edge(
                edge.target_key, edge.target_name, edge.target_file
            )
            if source is None or target is None:
                continue
            self._graph.add_edge(
                source,
                target,
                edge_type=edge.edge_type,
                confidence=edge.confidence,
                source_line=edge.source_line,
                source_file=edge.source_file,
                target_file=edge.target_file,
                snippet=edge.snippet,
                is_mock=getattr(edge, "is_mock", False),
                source_key=edge.source_key,
                target_key=edge.target_key,
                _order=order,
            )

    def _has_node(self, node_id: str) -> bool:
        if self._nx_graph is None and self._snap_view is not None:
            return self._snap_view.has_node(node_id)
        return node_id in self._graph

    def _node_field(self, node_id: str, col: int, field_name: str, default: Any = "") -> Any:
        if self._nx_graph is None and self._snap_view is not None:
            return self._snap_view.node_field(node_id, col, default)
        return self._graph.nodes.get(node_id, {}).get(field_name, default)

    def _iter_incoming_edges(self, symbol: str) -> list[tuple[str, dict[str, Any]]]:
        """Return (predecessor, edge_attrs) pairs for all multi-edges targeting symbol."""
        results: list[tuple[str, dict[str, Any]]] = []
        if self._nx_graph is None and self._snap_view is not None:
            results = self._snap_view.incoming_edges(symbol)
        else:
            pred_map = self._graph._pred.get(symbol)
            if pred_map:
                for pred, edge_dict in pred_map.items():
                    for attrs in edge_dict.values():
                        results.append((pred, attrs))
        groups = self._candidate_groups.get(symbol)
        if groups:
            for group in groups:
                results.extend(self._candidate_sources.get(group, []))
            if len(results) > 1:
                default_order = len(self.resolution.edges)
                first: dict[str, int] = {}
                for pred, attrs in results:
                    order = int(attrs.get("_order", default_order))
                    prev_o = first.get(pred)
                    if prev_o is None or order < prev_o:
                        first[pred] = order
                results.sort(key=lambda item: (first[item[0]], item[1].get("_order", 0)))
        return results

    def iter_edges(self) -> Iterator[tuple[str, str, dict[str, Any]]]:
        """Stream logical edges, including unmaterialized candidate matches."""
        if self._nx_graph is None and self._snap_view is not None:
            from blastradius.lazy_graph_view import edge_row_to_pair, ensure_snap_edges_loaded

            snap = self._snap_view._snap
            ensure_snap_edges_loaded(snap)
            ftbl: list[str] | None = snap.get("file_table")
            nids, nrows = self._snap_view.node_ids, self._snap_view.node_rows
            for erow in snap["edge_rows"]:
                yield edge_row_to_pair(erow, nids, nrows, ftbl)
        else:
            yield from self._graph.edges(data=True)
        for target, groups in self._candidate_groups.items():
            target_file = str(self._node_field(target, 1, "file", ""))
            for group in groups:
                for source, attrs in self._candidate_sources.get(group, []):
                    yield source, target, {
                        **attrs, "target_file": target_file,
                        "target_key": self._node_to_key.get(target, ""),
                    }

    def iter_file_dependencies(
        self,
        target_files: set[str] | None = None,
        source_files: set[str] | None = None,
    ) -> Iterator[tuple[str, str, str]]:
        """Yield bounded ``(source_file, target_file, provenance)`` dependencies."""
        if self._lazy_snap is not None:
            from blastradius.lazy_graph_view import expand_file_dependency_index

            raw_index = self._lazy_snap.get("dependency_file_index")
            index_version = self._lazy_snap.get("dependency_file_index_version")
            if isinstance(raw_index, dict) and index_version == 2:
                index = expand_file_dependency_index(
                    raw_index,
                    [str(path) for path in self._lazy_snap.get("dependency_node_file_table", [])],
                    self._lazy_snap.get("node_rows", []),
                )
                if index is not None:
                    yielded: set[tuple[str, str, str]] = set()
                    direct_targets = (
                        sorted(target_files)
                        if target_files is not None
                        else sorted(index["direct"])
                    )
                    for target in direct_targets:
                        sources = index["direct"].get(target, [])
                        if target_files is not None and target not in target_files:
                            continue
                        for source in sources:
                            if source_files is not None and source not in source_files:
                                continue
                            yielded.add((source, target, "direct"))
                    for target, groups in self._candidate_groups.items():
                        target_file = str(self._node_field(target, 1, "file", ""))
                        if target_files is not None and target_file not in target_files:
                            continue
                        for group in groups:
                            for source in index["candidate"].get(group, []):
                                if source_files is not None and source not in source_files:
                                    continue
                                yielded.add((source, target_file, "name-match-only"))
                    yield from sorted(yielded)
                    return
            elif isinstance(raw_index, dict):
                # Older snapshots did not index resolver-only edges.  Do not
                # interpret that incomplete index as an empty dependency set.
                from blastradius.performance_trace import TRACE

                TRACE.add_counts(legacy_dependency_index_fallback=1)
                yielded_legacy: set[tuple[str, str, str]] = set()
                for _source, _target, attrs in self.iter_edges():
                    source_file = str(attrs.get("source_file", ""))
                    target_file = str(attrs.get("target_file", ""))
                    if (
                        (target_files is None or target_file in target_files)
                        and (source_files is None or source_file in source_files)
                    ):
                        yielded_legacy.add(
                            (source_file, target_file, str(attrs.get("confidence", "direct")))
                        )
                yield from sorted(yielded_legacy)
                return
        if self._nx_graph is None:
            return
        yielded_nx: set[tuple[str, str, str]] = set()
        for source, target, attrs in self._graph.edges(data=True):
            source_file = str(attrs.get("source_file", self._graph.nodes[source].get("file", "")))
            target_file = str(attrs.get("target_file", self._graph.nodes[target].get("file", "")))
            if (
                (target_files is None or target_file in target_files)
                and (source_files is None or source_file in source_files)
            ):
                yielded_nx.add((source_file, target_file, str(attrs.get("confidence", "direct"))))
        yield from sorted(yielded_nx)

    def _resolve_symbol_nodes(self, symbol: str) -> list[str]:
        """Resolve a node id, dotted display name, or bare name to canonical node ids."""
        if self._has_node(symbol):
            return [symbol]
        self._ensure_symbol_indexes()
        nodes = self._display_index.get(symbol)
        if nodes:
            return sorted(nodes)
        nodes = self._bare_name_index.get(symbol)
        if nodes:
            return sorted(set(nodes))
        return []

    def get_callers_for_node(self, node_id: str) -> list[CallerInfo]:
        """Return all callers/references of one canonical graph node."""
        cached = self._callers_cache.get(node_id)
        if cached is not None:
            return list(cached)
        if not self._has_node(node_id):
            return []

        node_kind = str(self._node_field(node_id, 4, "kind", ""))
        target_name = self.display_name(node_id)
        allowed_types = (
            {"call", "type_ref", "inheritance", "pydantic_field", "jsx_prop"}
            if node_kind in ("class", "interface", "type")
            else {"call", "depends_inject", "jsx_prop", "server_action"}
        )

        raw_callers: list[tuple[str, CallerInfo]] = []
        for pred, attrs in self._iter_incoming_edges(node_id):
            etype = attrs.get("edge_type", "")
            if etype not in allowed_types:
                continue
            pred_kind = str(self._node_field(pred, 4, "kind", ""))
            pred_file = str(attrs.get("source_file") or self._node_field(pred, 1, "file", ""))
            display_fn = _display_name_in_file(
                self.display_name(pred), pred_file, pred_kind
            )
            raw_callers.append(
                (
                    etype,
                    CallerInfo(
                        file=pred_file,
                        line=int(
                            attrs.get("source_line") or self._node_field(pred, 2, "line_start", 0)
                        ),
                        enclosing_function=display_fn,
                        confidence=attrs.get("confidence", "name-match-only"),
                        snippet=attrs.get("snippet", ""),
                        target=target_name,
                        target_key=self._node_to_key.get(node_id, ""),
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
        self._callers_cache[node_id] = tuple(deduped)
        return list(deduped)

    def get_callers(self, symbol: str) -> list[CallerInfo]:
        """Return all callers/references of a definition symbol or dotted name."""
        nodes = self._resolve_symbol_nodes(symbol)
        if len(nodes) == 1:
            return self.get_callers_for_node(nodes[0])
        merged: list[CallerInfo] = []
        seen: set[tuple[str, str | None, int, str, str]] = set()
        for node in nodes:
            for caller in self.get_callers_for_node(node):
                key = (
                    caller.file,
                    caller.enclosing_function,
                    caller.line,
                    caller.target,
                    caller.target_key,
                )
                if key in seen:
                    continue
                seen.add(key)
                merged.append(caller)
        merged.sort(
            key=lambda c: (
                CONFIDENCE_ORDER.get(c.confidence, 99),
                c.file,
                c.line,
                c.enclosing_function or "",
                c.target,
                c.target_key,
            )
        )
        return merged

    def get_reverse_dependencies(
        self,
        symbol: str,
        max_depth: int = 10,
        allowed_edge_types: frozenset[str] | None = None,
    ) -> list[AffectedInfo]:
        """Run Pareto-label reverse traversal over call/import/DI/contract edges."""
        nodes = self._resolve_symbol_nodes(symbol)
        if not nodes:
            return []
        if len(nodes) == 1:
            return self._reverse_for_node(nodes[0], max_depth, allowed_edge_types)

        merged: dict[str, AffectedInfo] = {}
        for node in nodes:
            for dep in self._reverse_for_node(node, max_depth, allowed_edge_types):
                key = dep.key or f"{dep.file}::{dep.qualified_name}"
                previous = merged.get(key)
                if previous is None:
                    merged[key] = dep
                    continue
                if CONFIDENCE_ORDER.get(dep.confidence, 99) < CONFIDENCE_ORDER.get(
                    previous.confidence, 99
                ):
                    dep.sites = merge_call_sites(previous.sites, dep.sites)
                    merged[key] = dep
                else:
                    previous.sites = merge_call_sites(previous.sites, dep.sites)
        result = list(merged.values())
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

    def _reverse_for_node(
        self,
        symbol: str,
        max_depth: int = 10,
        allowed_edge_types: frozenset[str] | None = None,
    ) -> list[AffectedInfo]:
        """Run reverse traversal for one canonical graph node."""
        cache_key = (symbol, max_depth, allowed_edge_types)
        cached = self._reverse_cache.get(cache_key)
        if cached is not None:
            return _clone_affected(cached)

        active_edge_types = (
            allowed_edge_types if allowed_edge_types is not None else _TRAVERSAL_EDGE_TYPES
        )

        use_snap = self._nx_graph is None and self._snap_view is not None
        snap_view = self._snap_view
        snap_ctx = snap_view.incoming_context() if (use_snap and snap_view is not None) else None
        nodes_dict = None if use_snap else self._graph._node
        pred_adj = None if use_snap else self._graph._pred
        labels: dict[str, list[tuple[int, int, int]]] = {symbol: [(0, 0, 0)]}
        min_depth: dict[str, int] = {}
        best_record: dict[str, tuple[int, int, str, int, str, str]] = {}
        site_records: dict[str, list[tuple[str, int, str, str, int]]] = {}
        mock_nodes: set[str] = set()
        queue: deque[tuple[str, int, str, int]] = deque([(symbol, 0, "direct", 0)])
        conf_order = CONFIDENCE_ORDER
        transparent_types = _TRANSPARENT_EDGE_TYPES

        while queue:
            current, depth, cur_conf, hops = queue.popleft()
            if (depth, conf_order.get(cur_conf, 99), hops) not in labels[current]:
                continue
            if use_snap and snap_view is not None:
                cur_disp = str(snap_view.node_field(current, 0, current))
            else:
                assert nodes_dict is not None
                cur_disp = str(nodes_dict.get(current, {}).get("display_name", current))
            cur_is_closure = ".<locals>." in cur_disp
            if use_snap and snap_view is not None and snap_ctx is not None:
                inc_tuples = snap_view.incoming_edge_tuples_ctx(current, snap_ctx)
                if groups := self._candidate_groups.get(current):
                    for group in groups:
                        for pred, attrs in self._candidate_sources.get(group, []):
                            inc_tuples.append((
                                pred,
                                str(attrs.get("edge_type", "")),
                                str(attrs.get("confidence", "name-match-only")),
                                int(attrs.get("source_line", 0) or 0),
                                str(attrs.get("source_file", "")),
                                bool(attrs.get("is_mock", False)),
                                int(attrs.get("_order", 0)),
                            ))
                    if len(inc_tuples) > 1:
                        first_ord: dict[str, int] = {}
                        for tup in inc_tuples:
                            prev_o = first_ord.get(tup[0])
                            if prev_o is None or tup[6] < prev_o:
                                first_ord[tup[0]] = tup[6]
                        inc_tuples.sort(key=lambda t: (first_ord[t[0]], t[6]))
            else:
                inc_tuples = [
                    (
                        pred,
                        str(attrs.get("edge_type", "")),
                        str(attrs.get("confidence", "name-match-only")),
                        int(attrs.get("source_line", 0) or 0),
                        str(attrs.get("source_file", "")),
                        bool(attrs.get("is_mock", False)),
                        int(attrs.get("_order", 0)),
                    )
                    for pred, attrs in self._iter_incoming_edges(current)
                ]
            for pred, etype, edge_conf, raw_line, raw_sf, is_mock_edge, _ord in inc_tuples:
                is_closure_inject = etype == "depends_inject" and cur_is_closure
                is_transparent = etype in transparent_types or is_closure_inject
                if not is_transparent and etype not in active_edge_types:
                    continue
                if pred == symbol:
                    continue

                if is_transparent:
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

                if use_snap and snap_view is not None:
                    p_idx = snap_view.node_idx.get(pred)
                    p_row = snap_view.node_rows[p_idx] if p_idx is not None else None
                    p_file = str(p_row[1]) if p_row is not None else ""
                    p_line = int(p_row[2]) if p_row is not None else 0
                else:
                    assert nodes_dict is not None
                    pred_data = nodes_dict.get(pred, {})
                    p_file = str(pred_data.get("file", ""))
                    p_line = int(pred_data.get("line_start", 0))
                callsite_file = raw_sf or p_file
                callsite_line = raw_line or p_line
                if is_mock_edge:
                    mock_nodes.add(pred)

                site_records.setdefault(pred, []).append(
                    (eff_conf, next_depth, etype, callsite_file, callsite_line)
                )

                prev_min = min_depth.get(pred)
                if prev_min is None or next_depth < prev_min:
                    min_depth[pred] = next_depth

                eff_rank = conf_order.get(eff_conf, 99)
                cand_key = (eff_rank, next_depth, callsite_file, callsite_line, etype, eff_conf)
                prev_rec = best_record.get(pred)
                if prev_rec is None or cand_key < prev_rec:
                    best_record[pred] = cand_key

                # Do not propagate unconfirmed lexical candidates transitively;
                # depth-1 candidates are recorded above without multi-hop fanout.
                if eff_conf == "name-match-only":
                    continue

                if next_depth >= max_depth:
                    if use_snap and snap_view is not None and snap_ctx is not None:
                        p_idx_chk = snap_ctx[5].get(pred)
                        has_pred_edges = p_idx_chk is not None and p_idx_chk in snap_ctx[0]
                    else:
                        assert pred_adj is not None
                        has_pred_edges = bool(pred_adj.get(pred))
                    if not has_pred_edges:
                        continue
                existing_labels = labels.get(pred)
                if existing_labels is not None:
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
                else:
                    labels[pred] = [(next_depth, eff_rank, next_hops)]
                if is_transparent:
                    queue.appendleft((pred, next_depth, eff_conf, next_hops))
                else:
                    queue.append((pred, next_depth, eff_conf, next_hops))

        best_record.pop(symbol, None)
        min_depth.pop(symbol, None)

        affected_by_file_has_defs: set[str] = set()
        for node in best_record:
            if use_snap and snap_view is not None:
                idx = snap_view.node_idx.get(node)
                if idx is None:
                    continue
                row = snap_view.node_rows[idx]
                if row[4] not in (
                    "module", "jsx_prop_slot", "pydantic_field_slot", "db_table_slot"
                ):
                    affected_by_file_has_defs.add(str(row[1]))
            else:
                assert nodes_dict is not None
                ndata = nodes_dict.get(node, {})
                if ndata.get("kind", "") not in (
                    "module", "jsx_prop_slot", "pydantic_field_slot", "db_table_slot"
                ):
                    affected_by_file_has_defs.add(str(ndata.get("file", "")))

        result: list[AffectedInfo] = []
        for node, rec in best_record.items():
            if use_snap and snap_view is not None:
                idx = snap_view.node_idx.get(node)
                if idx is None:
                    continue
                row = snap_view.node_rows[idx]
                kind = str(row[4])
                file_path = str(row[1])
                disp = str(row[0])
                line_start = int(row[2])
            else:
                assert nodes_dict is not None
                node_data = nodes_dict.get(node, {})
                kind = str(node_data.get("kind", ""))
                file_path = str(node_data.get("file", ""))
                disp = str(node_data.get("display_name", node))
                line_start = int(node_data.get("line_start", 0))
            if kind in ("jsx_prop_slot", "pydantic_field_slot"):
                continue
            if not file_path:
                continue
            if kind == "module" and file_path in affected_by_file_has_defs:
                continue
            display_fn = _display_name_in_file(disp, file_path, kind)
            _rec_rank, rec_depth, rec_file, rec_line, rec_etype, rec_conf = rec
            mdepth = min_depth.get(node, rec_depth)
            raw_tuples = site_records.get(node, ())
            if len(raw_tuples) == 1:
                t0 = raw_tuples[0]
                if t0[1] == rec_depth and t0[0] == rec_conf:
                    sites = [
                        CallSiteRecord(
                            confidence=t0[0],
                            depth=t0[1],
                            edge_type=t0[2],
                            file=t0[3],
                            line=t0[4],
                        )
                    ]
                else:
                    sites = []
            else:
                site_objs = [
                    CallSiteRecord(
                        confidence=t[0], depth=t[1], edge_type=t[2], file=t[3], line=t[4]
                    )
                    for t in raw_tuples
                    if t[1] == rec_depth and t[0] == rec_conf
                ]
                sites = merge_call_sites(site_objs) if len(site_objs) > 1 else site_objs
            result.append(
                AffectedInfo(
                    file=file_path,
                    function=display_fn,
                    qualified_name=disp,
                    line=line_start,
                    depth=mdepth,
                    confidence=rec_conf,
                    best_depth=max(1, rec_depth),
                    edge_type=rec_etype,
                    callsite_file=rec_file,
                    callsite_line=rec_line,
                    is_mock=(node in mock_nodes),
                    key=self._node_to_key.get(node, ""),
                    sites=sites,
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
        self._reverse_cache[cache_key] = tuple(result)
        return _clone_affected(result)

    def find_definitions(self, name: str) -> list[NodeInfo]:
        """Look up definition nodes by qualified name, re-export alias, suffix, or bare name."""
        self._ensure_symbol_indexes()
        candidates: list[str] = []

        canonical = self._reexport_aliases.get(name, name)
        candidates.extend(self._resolve_symbol_nodes(canonical))
        if not candidates and "." in name:
            # Handle re-exported Class.method (e.g. models.User.save -> models.user.User.save)
            parts = name.split(".")
            for i in range(len(parts) - 1, 0, -1):
                prefix = ".".join(parts[:i])
                if prefix in self._reexport_aliases:
                    remapped = f"{self._reexport_aliases[prefix]}.{'.'.join(parts[i:])}"
                    candidates.extend(self._resolve_symbol_nodes(remapped))

            if not candidates:
                suffix = f".{name}"
                for display, node_ids in sorted(self._display_index.items()):
                    if display.endswith(suffix):
                        candidates.extend(node_ids)
        elif not candidates:
            candidates.extend(self._bare_name_index.get(name, []))

        result: list[NodeInfo] = []
        seen: set[str] = set()
        for node_id in candidates:
            if node_id in seen:
                continue
            data = self.get_node_data(node_id)
            if data is None:
                continue
            seen.add(node_id)
            if data.get("kind") == "module":
                continue
            display = self.display_name(node_id)
            result.append(
                NodeInfo(
                    name=display,
                    short_name=display.rsplit(".", 1)[-1],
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
                    key=self._node_to_key.get(node_id, ""),
                )
            )

        result.sort(key=lambda n: (n.file, n.line_start, n.name, n.key))
        return result

    def find_test_files(
        self,
        source_symbols: list[str],
        affected_entries: list[AffectedInfo],
    ) -> list[TestFileInfo]:
        """Find test files connected via graph edges to source or affected symbols."""
        use_snap = self._nx_graph is None and self._snap_view is not None
        snap_view = self._snap_view
        source_set: set[str] = set()
        for sym in source_symbols:
            if self._has_node(sym):
                source_set.add(sym)
            elif (by_key := self.node_for_key(sym)) is not None:
                source_set.add(by_key)
            else:
                source_set.update(self._resolve_symbol_nodes(sym))
        nodes_dict = None if use_snap else self._graph._node
        affected_map: dict[str, str] = {}
        for entry in affected_entries:
            if entry.key and self._has_node(entry.key):
                node: str | None = entry.key
            else:
                node = self.node_for_key(entry.key) if entry.key else None
            if node is None:
                nodes = self._resolve_symbol_nodes(entry.qualified_name or "")
                node = next(
                    (
                        cand
                        for cand in nodes
                        if str(self._node_field(cand, 1, "file", "")) == entry.file
                    ),
                    nodes[0] if nodes else "",
                )
            if node:
                affected_map[node] = entry.confidence
        target_set = source_set | set(affected_map)

        snap_ctx = snap_view.incoming_context() if (use_snap and snap_view is not None) else None
        test_incoming: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for target in target_set:
            if not self._has_node(target):
                continue
            if use_snap and snap_view is not None and snap_ctx is not None:
                for pred, attrs in snap_view.incoming_test_edges_ctx(
                    target, is_test_file, snap_ctx
                ):
                    test_incoming.setdefault(target, []).append((pred, attrs))
            else:
                assert nodes_dict is not None
                for pred, _, attrs in self._graph.in_edges(target, data=True):
                    pred_file = (
                        attrs.get("source_file") or nodes_dict.get(pred, {}).get("file", "")
                    )
                    if pred_file and is_test_file(pred_file):
                        test_incoming.setdefault(target, []).append((pred, attrs))
        candidate_test_sources: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for target in target_set:
            for group in self._candidate_groups.get(target, []):
                if group not in candidate_test_sources:
                    candidate_test_sources[group] = [
                        (pred, attrs)
                        for pred, attrs in self._candidate_sources.get(group, [])
                        if is_test_file(
                            str(
                                attrs.get("source_file")
                                or self._node_field(pred, 1, "file", "")
                            )
                        )
                    ]
                test_incoming.setdefault(target, []).extend(candidate_test_sources[group])

        file_refs: dict[str, set[str]] = {}
        file_conf: dict[str, str] = {}

        for target in target_set:
            if not self._has_node(target):
                continue
            is_source = target in source_set
            target_short = self.display_name(target).rsplit(".", 1)[-1]

            for pred, attrs in test_incoming.get(target, []):
                pred_file = str(
                    attrs.get("source_file") or self._node_field(pred, 1, "file", "")
                )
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
                    file_refs[a.file].add(
                        self.display_name(source_symbols[0]).rsplit(".", 1)[-1]
                    )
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
        file_facts: Mapping[str, FileFacts],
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

        suppressed_sites: frozenset[tuple[str, int]] = getattr(
            self.resolution, "suppressed_client_sites", frozenset()
        )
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
                if ep.role == "client" and ep.protocol == "http" and (
                    rkey in client_override_keys or (ep.file, ep.line) in suppressed_sites
                ):
                    continue
                if ep.role == "server":
                    continue
                norm_path, is_param = _normalize_contract_path(ep.path)
                self._endpoints_by_norm_path.setdefault(norm_path, []).append((ep, is_param))

        for cli_ep in extra_client_endpoints:
            norm_path, is_param = _normalize_contract_path(cli_ep.path)
            self._endpoints_by_norm_path.setdefault(norm_path, []).append((cli_ep, is_param))

        for ep in mounted_server_endpoints(file_facts.values(), route_map):
            norm_path, is_param = _normalize_contract_path(ep.path)
            self._endpoints_by_norm_path.setdefault(norm_path, []).append((ep, is_param))

        # Populate directed api_contract edges from client callers to backend handlers,
        # gated by service ownership so ambiguous cross-service routes never emit
        # direct edges.
        server_by_key: dict[tuple[str, int, str], tuple[ContractEndpoint, bool]] = {}
        ambiguous_paths: set[str] = set()
        for _norm_path, ep_items in self._endpoints_by_norm_path.items():
            non_test_eps = [
                (ep, is_param) for ep, is_param in ep_items if not is_test_file(ep.file)
            ]
            servers = [(ep, is_param) for ep, is_param in non_test_eps if ep.role == "server"]
            clients = [(ep, is_param) for ep, is_param in non_test_eps if ep.role == "client"]
            if not (servers and clients):
                continue
            for srv_ep, srv_param in servers:
                server_by_key.setdefault(
                    (srv_ep.file, srv_ep.line, srv_ep.symbol), (srv_ep, srv_param)
                )
            for cli_ep, cli_param in clients:
                frontend_root = self._ownership_index.frontend_root_of_file.get(cli_ep.file)
                evidence = corroborated_service_for_request(
                    frontend_root, _norm_path, self._ownership_index
                )
                call = FrontendCall(
                    path=_norm_path,
                    method=cli_ep.method,
                    frontend_root=frontend_root,
                    evidence_service=evidence,
                )
                candidates = tuple(
                    srv_ep
                    for srv_ep, _ in servers
                    if not (
                        srv_ep.method != cli_ep.method
                        and srv_ep.method != "ANY"
                        and cli_ep.method != "ANY"
                    )
                )
                decision = match_http_service_ownership(
                    call, candidates, self._ownership_index
                )
                if decision.status != "owned":
                    if (
                        decision.warning
                        and _norm_path not in ambiguous_paths
                    ):
                        ambiguous_paths.add(_norm_path)
                        self.warnings.append(decision.warning)
                    continue
                for srv_ep in decision.matched_endpoints:
                    srv_entry = server_by_key.get(
                        (srv_ep.file, srv_ep.line, srv_ep.symbol)
                    )
                    if srv_entry is None:
                        continue
                    srv_ep_resolved, srv_param = srv_entry
                    if (
                        cli_ep.symbol not in self._display_index
                        or srv_ep_resolved.symbol not in self._display_index
                    ):
                        continue
                    cli_node = self._node_for_name_in_file(cli_ep.symbol, cli_ep.file)
                    srv_node = self._node_for_name_in_file(
                        srv_ep_resolved.symbol, srv_ep_resolved.file
                    )
                    if cli_node is None or srv_node is None:
                        continue
                    edge_conf = "via-import" if (cli_param or srv_param) else "direct"
                    self._accepted_http_contracts.setdefault(_norm_path, []).append(
                        (cli_ep, srv_ep_resolved, cli_param or srv_param)
                    )
                    self._graph.add_edge(
                        cli_node,
                        srv_node,
                        edge_type="api_contract",
                        confidence=edge_conf,
                        source_line=cli_ep.line,
                        source_file=cli_ep.file,
                        target_file=srv_ep_resolved.file,
                        snippet="",
                        is_mock=False,
                        source_key=self._node_to_key.get(cli_node, ""),
                        target_key=self._node_to_key.get(srv_node, ""),
                        _order=-1,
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
            http_servers = [ep for ep in servers if ep.protocol == "http"]
            http_clients = [ep for ep in clients if ep.protocol == "http"]
            if http_servers and http_clients:
                accepted = self._accepted_http_contracts.get(norm_path, [])
                if not accepted:
                    continue
                accepted_eps = [ep for pair in accepted for ep in pair[:2]]
                any_param = any(p for _, _, p in accepted)
                srv_methods = {srv.method for _, srv, _ in accepted}
                conf = "direct" if not any_param else "name-match-only"
                method_label = sorted(srv_methods)[0] if len(srv_methods) == 1 else "ANY"
                sites = sorted(
                    (
                        {
                            "file": ep.file,
                            "line": ep.line,
                            "role": f"{ep.role}:{ep.method}",
                            "symbol": ep.symbol,
                        }
                        for ep in accepted_eps
                    ),
                    key=lambda s: (s["file"], s["line"], s["role"], s["symbol"]),
                )
                # Deduplicate identical site dicts deterministically
                dedup_sites: list[dict[str, Any]] = []
                for s in sites:
                    if s not in dedup_sites:
                        dedup_sites.append(s)
                matches.append(
                    ContractMatch(
                        kind="api_contract",
                        name=f"{method_label} {norm_path}",
                        confidence=conf,
                        sites=dedup_sites,
                    )
                )
                continue
            if http_servers and len(http_servers) >= 2:
                server_services = {
                    self._ownership_index.file_service.get(ep.file, ".") for ep in http_servers
                }
                if len(server_services) > 1:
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
        """Return canonical node ids of all non-module definitions in posix_file."""
        self._ensure_symbol_indexes()
        return list(self._file_to_symbols.get(posix_file, []))

    def display_name(self, symbol: str) -> str:
        """Return the dotted display name for a canonical node id or dotted name."""
        if self._has_node(symbol):
            return str(self._node_field(symbol, 0, "display_name", symbol))
        return symbol

    def key_for_symbol(self, symbol: str) -> str:
        """Return the canonical declaration key for a node id or dotted name."""
        if symbol in self._node_to_key:
            return self._node_to_key[symbol]
        nodes = self._resolve_symbol_nodes(symbol)
        if nodes:
            return self._node_to_key.get(nodes[0], "")
        return ""

    def node_for_key(self, key: str) -> str | None:
        """Return the graph node id for a canonical declaration key."""
        return self._key_to_node.get(key)

    def is_ambiguous_display(self, name: str) -> bool:
        """Return True when more than one canonical declaration shares a display name."""
        self._ensure_symbol_indexes()
        return len(self._display_index.get(name, [])) > 1

    def get_node_data(self, symbol: str) -> dict[str, Any] | None:
        """Return raw node attributes, or None if not found."""
        if self._nx_graph is None and self._snap_view is not None:
            if (direct := self._snap_view.node_attrs(symbol)) is not None:
                return direct
            nodes = self._resolve_symbol_nodes(symbol)
            return self._snap_view.node_attrs(nodes[0]) if nodes else None
        if symbol in self._graph:
            return dict(self._graph.nodes[symbol])
        nodes = self._resolve_symbol_nodes(symbol)
        if nodes:
            return dict(self._graph.nodes[nodes[0]])
        return None

    def has_module(self, posix_file: str) -> bool:
        """Return True if a module node exists for posix_file."""
        return self.module_node(posix_file) is not None

    def module_node(self, posix_file: str) -> str | None:
        """Return the canonical node id for a file's module declaration."""
        mod_key = self._identity.module_keys.get(posix_file)
        if mod_key and mod_key in self._key_to_node:
            return self._key_to_node[mod_key]
        self._ensure_symbol_indexes()
        mod_qn = module_path_for_file(posix_file)
        for node in self._display_index.get(mod_qn, []):
            if self._node_field(node, 4, "kind", "") == "module" and (
                self._node_field(node, 1, "file", "") == posix_file
            ):
                return node
        return None

    def high_fan_in_files(self, threshold: int = 5) -> list[str]:
        """Return sorted files containing a symbol with at least ``threshold`` callers."""
        self._ensure_symbol_indexes()
        cached = self._high_fan_in_cache.get(threshold)
        if cached is not None:
            return list(cached)
        candidate_counts = {
            group: len({(source, attrs["source_file"], attrs["source_line"])
                        for source, attrs in sources})
            for group, sources in self._candidate_sources.items()
        }

        def meets_threshold(symbol: str) -> bool:
            if any(candidate_counts.get(group, 0) >= threshold
                   for group in self._candidate_groups.get(symbol, [])):
                return True
            return len(self.get_callers_for_node(symbol)) >= threshold

        files = sorted(
            file_path
            for file_path, symbols in self._file_to_symbols.items()
            if any(meets_threshold(symbol) for symbol in symbols)
        )
        self._high_fan_in_cache[threshold] = files
        return list(files)

    @property
    def node_count(self) -> int:
        return int(self._graph.number_of_nodes())

    @property
    def snapshot_node_count(self) -> int:
        """Return the persisted node count without materializing NetworkX."""
        if self._lazy_snap is not None:
            return len(self._lazy_snap.get("node_ids", ()))
        return self.node_count

    @property
    def edge_count(self) -> int:
        return int(self._graph.number_of_edges())

    @property
    def canonical_edge_count(self) -> int:
        """Return persisted graph edge rows without counting expanded resolver records."""
        if self._canonical_edge_counts is not None:
            return int(self._canonical_edge_counts.get("edge_row_count", 0))
        return self.edge_count

    @property
    def expanded_edge_count(self) -> int:
        """Return resolver records, including candidate and extra records."""
        if self._canonical_edge_counts is not None:
            return int(self._canonical_edge_counts.get("res_edge_count", 0))
        return len(self.resolution.edges)


def build_graph(
    resolution: ResolutionResult,
    file_facts: Mapping[str, FileFacts],
    repo_root: Path | None = None,
    *,
    ownership_index: OwnershipIndex | None = None,
    prebuilt_graph: dict[str, Any] | None = None,
) -> BlastGraph:
    """Build a BlastGraph from resolution output and file facts."""
    return BlastGraph(
        resolution,
        file_facts,
        repo_root,
        ownership_index=ownership_index,
        prebuilt_graph=prebuilt_graph,
    )
