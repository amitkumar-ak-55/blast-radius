"""Cross-file database table/column contract resolution.

Builds a unified table registry from SQLAlchemy, Prisma, and Drizzle
``DbTableDef`` records plus Prisma delegates, resolves every ``DbTableRef``
against it, and emits directional ``"db_contract"`` edges plus transparent
``"db_contract_slot"`` edges into virtual ``TABLE:<name>`` hub nodes.

Topology (never symmetric query <-> query):

    consumer_qn --db_contract (conf)--> TABLE:<norm_table>
    TABLE:<norm_table> --db_contract_slot (transparent, direct)--> producer_qn
    model_symbol --db_contract (direct)--> migration_caller_qn

Producers are both ``DbTableDef`` schemas and ``migration`` steps (Alembic),
so editing a migration reaches both ORM models, subsequent migrations, and
downstream queries/raw SQL while editing a single query never fans out to
unrelated queries.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from blastradius.extractors.db_sql_helpers import normalize_table_name
from blastradius.extractors.models import DbTableDef, DbTableRef
from blastradius.indexer import FileFacts

if TYPE_CHECKING:
    from blastradius.resolver import ResolvedEdge

SymbolResolver = Callable[[str, str], tuple[str, str, str] | None]


def _delegate_name(model_name: str) -> str:
    if not model_name:
        return model_name
    return model_name[0].lower() + model_name[1:]


def _match_ref_table(
    norm: str,
    norm_to_defs: dict[str, list[DbTableDef]],
) -> tuple[str, str]:
    """Return (hub_name, confidence) for a normalized reference."""
    if norm in norm_to_defs:
        return norm, "direct"
    if "." not in norm:
        candidates = sorted({
            table for table in norm_to_defs if table.rsplit(".", 1)[-1] == norm
        })
        if len(candidates) == 1:
            return candidates[0], "name-match-only"
        return norm, "name-match-only"
    unqualified = norm.rsplit(".", 1)[-1]
    if unqualified in norm_to_defs:
        return unqualified, "name-match-only"
    return norm, "name-match-only"


@dataclass(frozen=True)
class DbContractRecord:
    """A single DB table site (definition or reference) for contract surfacing."""

    table_name: str
    role: str
    file: str
    line: int
    symbol: str
    confidence: str
    column_name: str | None = None
    access_kind: str = ""


@dataclass(frozen=True)
class DbContractResolution:
    """Output of :func:`resolve_db_contracts`."""

    edges: tuple[ResolvedEdge, ...] = ()
    records: tuple[DbContractRecord, ...] = ()


def _resolve_ref_table(
    ref: DbTableRef,
    ref_file: str,
    symbol_to_def: dict[str, DbTableDef],
    norm_to_defs: dict[str, list[DbTableDef]],
    delegate_to_def: dict[str, DbTableDef],
    resolve_symbol: SymbolResolver,
) -> tuple[str | None, str | None]:
    """Return (normalized_table, confidence) for a ref, or (None, None) when unverifiable."""
    table = ref.table_name
    if table.startswith("sym:"):
        expr = table[len("sym:") :]
        resolved = resolve_symbol(expr, ref_file)
        if resolved is None:
            return None, None
        defn = symbol_to_def.get(resolved[0])
        if defn is None:
            return None, None
        return normalize_table_name(defn.table_name), resolved[2]
    if table.startswith("prisma:"):
        delegate = table[len("prisma:") :]
        defn = delegate_to_def.get(delegate)
        if defn is None:
            return None, None
        return normalize_table_name(defn.table_name), "direct"
    return _match_ref_table(normalize_table_name(table), norm_to_defs)


def resolve_db_contracts(
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
    module_index: dict[str, str],
    qualified_index: dict[str, list[tuple[str, str]]],
    reexport_aliases: dict[str, str],
    resolve_symbol: SymbolResolver,
) -> DbContractResolution:
    """Resolve all DB table refs into directional edges and contract records."""
    del import_map, module_index, qualified_index, reexport_aliases
    from blastradius.resolver import ResolvedEdge

    norm_to_defs: dict[str, list[DbTableDef]] = {}
    symbol_to_def: dict[str, DbTableDef] = {}
    delegate_to_def: dict[str, DbTableDef] = {}
    for facts in file_facts.values():
        for defn in facts.db_table_defs:
            norm = normalize_table_name(defn.table_name)
            norm_to_defs.setdefault(norm, []).append(defn)
            symbol_to_def[defn.model_symbol] = defn
            if defn.orm == "prisma":
                model_name = defn.model_symbol.rsplit(".", 1)[-1]
                delegate_to_def[_delegate_name(model_name)] = defn

    edges: list[ResolvedEdge] = []
    records: list[DbContractRecord] = []

    for defn in sorted(
        (d for facts in file_facts.values() for d in facts.db_table_defs),
        key=lambda d: (d.file, d.line, d.model_symbol),
    ):
        norm = normalize_table_name(defn.table_name)
        records.append(
            DbContractRecord(
                table_name=norm,
                role=f"def:{defn.orm}",
                file=defn.file,
                line=defn.line,
                symbol=defn.model_symbol,
                confidence="direct",
            )
        )

    # Track unique schema producers per table so TABLE -> producer edges are emitted once.
    producers_by_table: dict[str, dict[str, str]] = {}
    for norm, defs in norm_to_defs.items():
        for defn in defs:
            producers_by_table.setdefault(norm, {})[defn.model_symbol] = defn.file

    migrations_by_table: dict[str, list[tuple[str, str]]] = {}

    for ref_file in sorted(file_facts):
        for ref in file_facts[ref_file].db_table_refs:
            ref_norm, confidence = _resolve_ref_table(
                ref, ref_file, symbol_to_def, norm_to_defs, delegate_to_def, resolve_symbol
            )
            if ref_norm is None:
                continue
            conf = confidence or "name-match-only"
            table_node = f"TABLE:{ref_norm}"
            caller = ref.caller_symbol
            records.append(
                DbContractRecord(
                    table_name=ref_norm,
                    role=f"ref:{ref.access_kind}",
                    file=ref_file,
                    line=ref.line,
                    symbol=caller,
                    confidence=conf,
                    column_name=ref.column_name,
                    access_kind=ref.access_kind,
                )
            )
            edges.append(
                ResolvedEdge(
                    source_file=ref_file,
                    source_name=caller,
                    source_line=ref.line,
                    target_file=ref_file,
                    target_name=table_node,
                    edge_type="db_contract",
                    confidence=conf,
                    snippet="",
                )
            )
            if ref.access_kind == "migration":
                producers_by_table.setdefault(ref_norm, {})[caller] = ref_file
                migrations_by_table.setdefault(ref_norm, []).append((ref_file, caller))

    # Connect table hub to each unique schema producer (ORM defs + migrations).
    for norm in sorted(producers_by_table):
        table_node = f"TABLE:{norm}"
        for prod_sym, prod_file in sorted(producers_by_table[norm].items()):
            edges.append(
                ResolvedEdge(
                    source_file=prod_file,
                    source_name=table_node,
                    source_line=0,
                    target_file=prod_file,
                    target_name=prod_sym,
                    edge_type="db_contract_slot",
                    confidence="direct",
                    snippet="",
                )
            )

    # Connect ORM models -> migration symbols so editing a migration also reaches models.
    seen_mig_links: set[tuple[str, str]] = set()
    for norm, mig_sites in sorted(migrations_by_table.items()):
        for defn in norm_to_defs.get(norm, ()):
            for mig_file, mig_caller in mig_sites:
                pair = (defn.model_symbol, mig_caller)
                if pair in seen_mig_links:
                    continue
                seen_mig_links.add(pair)
                edges.append(
                    ResolvedEdge(
                        source_file=defn.file,
                        source_name=defn.model_symbol,
                        source_line=defn.line,
                        target_file=mig_file,
                        target_name=mig_caller,
                        edge_type="db_contract",
                        confidence="direct",
                        snippet="",
                    )
                )

    return DbContractResolution(edges=tuple(edges), records=tuple(records))
