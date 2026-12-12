"""Database extraction for TypeScript, Prisma, and Drizzle files.

Parses ``schema.prisma`` files deterministically without third-party runtime
dependencies and extracts Drizzle ORM, Prisma Client, and scoped raw SQL
references from Tree-sitter TS/TSX ASTs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from blastradius.extractors.db_sql_helpers import SQL_DML_DDL_RE, extract_sql_table_names
from blastradius.extractors.models import DbTableDef, DbTableRef
from blastradius.extractors.nextjs_helpers import _callee, _strip_quotes, _text
from blastradius.indexer import Definition, FileFacts, module_path_for_file

if TYPE_CHECKING:
    import tree_sitter

_PRISMA_MODEL_RE = re.compile(r"^\s*model\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{")
_PRISMA_MODEL_MAP_RE = re.compile(r'@@map\(\s*["\']([^"\']+)["\']\s*\)')
_PRISMA_FIELD_MAP_RE = re.compile(r'(?<!@)@map\(\s*["\']([^"\']+)["\']\s*\)')
_RELATION_SKIP = re.compile(r"\[\]$")

_DRIZZLE_TABLE_CTORS: frozenset[str] = frozenset({"pgTable", "mysqlTable", "sqliteTable"})
_DRIZZLE_QUERY_METHODS: frozenset[str] = frozenset({"from", "insert", "update", "delete"})
_PRISMA_OPS: frozenset[str] = frozenset({
    "findUnique",
    "findUniqueOrThrow",
    "findFirst",
    "findFirstOrThrow",
    "findMany",
    "create",
    "createMany",
    "createManyAndReturn",
    "update",
    "updateMany",
    "upsert",
    "delete",
    "deleteMany",
    "count",
    "aggregate",
    "groupBy",
})
_PRISMA_RAW_SAFE: frozenset[str] = frozenset({"$queryRaw", "$executeRaw"})
_PRISMA_COL_KEYS: frozenset[str] = frozenset({"where", "select", "data", "orderBy"})


@dataclass(frozen=True)
class TsDbExtraction:
    """Extraction bundle returned by :func:`extract_ts_db`."""

    db_table_defs: tuple[DbTableDef, ...] = ()
    db_table_refs: tuple[DbTableRef, ...] = ()
    definitions: tuple[Definition, ...] = ()


def _first_string_arg(args_node: tree_sitter.Node | None, src_bytes: bytes) -> str | None:
    if args_node is None:
        return None
    for ch in args_node.named_children:
        if ch.type == "string":
            return _strip_quotes(_text(ch, src_bytes))
    return None


def _object_property_keys(obj_node: tree_sitter.Node | None, src_bytes: bytes) -> list[str]:
    keys: list[str] = []
    if obj_node is None or obj_node.type != "object_literal":
        return keys
    for ch in obj_node.named_children:
        if ch.type == "pair":
            key = ch.child_by_field_name("key")
            if key is not None:
                keys.append(_strip_quotes(_text(key, src_bytes)))
    return keys


def _arrow_or_fn_value(val: tree_sitter.Node) -> tree_sitter.Node | None:
    if val.type in ("arrow_function", "function_expression"):
        return val
    return None


def parse_prisma_schema(file_posix: str, source: str, lines: list[str]) -> FileFacts:
    """Parse ``schema.prisma`` deterministically into ``Definition`` and ``DbTableDef`` facts."""
    definitions: list[Definition] = []
    db_table_defs: list[DbTableDef] = []
    mod_prefix = module_path_for_file(file_posix)

    i = 0
    n = len(lines)
    while i < n:
        match = _PRISMA_MODEL_RE.match(lines[i])
        if not match:
            i += 1
            continue
        model_name = match.group(1)
        start_ln = i + 1
        depth = lines[i].count("{") - lines[i].count("}")
        j = i + 1
        while j < n and depth > 0:
            depth += lines[j].count("{") - lines[j].count("}")
            j += 1
        end_ln = max(start_ln, min(j, n))

        mapped_table: str | None = None
        columns: list[str] = []
        for k in range(i + 1, j):
            raw_line = lines[k].split("//", 1)[0].strip()
            if not raw_line:
                continue
            if raw_line.startswith(("@@", "@")):
                if not mapped_table:
                    mm = _PRISMA_MODEL_MAP_RE.search(raw_line)
                    if mm:
                        mapped_table = mm.group(1)
                continue
            parts = raw_line.split()
            if len(parts) < 2 or _RELATION_SKIP.search(parts[1]) or "@relation" in raw_line:
                continue
            field_name = parts[0]
            if field_name not in columns:
                columns.append(field_name)
            fm = _PRISMA_FIELD_MAP_RE.search(raw_line)
            if fm and fm.group(1) not in columns:
                columns.append(fm.group(1))

        table_name = mapped_table or model_name.lower()
        definitions.append(
            Definition(
                name=model_name,
                qualified_name=f"{mod_prefix}.{model_name}",
                file=file_posix,
                line_start=start_ln,
                line_end=end_ln,
                kind="db_model",
                signature=f"model {model_name}",
                docstring=f"@@map({mapped_table})" if mapped_table else "",
            )
        )
        db_table_defs.append(
            DbTableDef(
                table_name=table_name,
                model_symbol=f"{mod_prefix}.{model_name}",
                file=file_posix,
                columns=tuple(columns),
                line=start_ln,
                orm="prisma",
            )
        )
        i = j

    return FileFacts(
        file=file_posix,
        language="prisma",
        line_count=len(lines),
        definitions=definitions,
        db_table_defs=db_table_defs,
    )


def _prisma_static_cols(
    args_node: tree_sitter.Node,
    refs: list[DbTableRef],
    file_posix: str,
    caller: str,
    ln: int,
    delegate: str,
    src_bytes: bytes,
) -> None:
    targets = list(args_node.named_children)
    obj_nodes = [n for n in targets if n.type == "object_literal"]
    for obj in obj_nodes:
        for pair in obj.named_children:
            if pair.type != "pair":
                continue
            key = pair.child_by_field_name("key")
            val = pair.child_by_field_name("value")
            if key is None or val is None or val.type != "object_literal":
                continue
            if _text(key, src_bytes) not in _PRISMA_COL_KEYS:
                continue
            for col in _object_property_keys(val, src_bytes):
                refs.append(
                    DbTableRef(
                        table_name=f"prisma:{delegate}",
                        column_name=col,
                        caller_symbol=caller,
                        file=file_posix,
                        line=ln,
                        access_kind="query",
                    )
                )


def extract_ts_db(
    root: tree_sitter.Node,
    file_posix: str,
    mod_prefix: str,
    src_bytes: bytes,
    lines: list[str],
) -> TsDbExtraction:
    """Extract Drizzle tables/queries, Prisma client calls, and static TS raw SQL refs."""
    del lines  # Blind spots (dynamic SQL) are handled centrally by blind_spots_ts.
    defs: list[DbTableDef] = []
    refs: list[DbTableRef] = []
    definitions: list[Definition] = []
    drizzle_tables: dict[str, str] = {}
    source_text = src_bytes.decode("utf-8", errors="replace")
    prisma_client_imported = "@prisma/client" in source_text
    prisma_binding = re.search(
        r"\bimport\s*\{[^}]*\bprisma\b[^}]*\}\s*from\s*['\"]", source_text
    ) is not None

    def _caller(scope_stack: list[str]) -> str:
        return f"{mod_prefix}.{'.'.join(scope_stack)}" if scope_stack else mod_prefix

    def _add_ref(
        caller: str,
        ln: int,
        table: str,
        column: str | None,
        access_kind: str,
    ) -> None:
        refs.append(
            DbTableRef(
                table_name=table,
                column_name=column,
                caller_symbol=caller,
                file=file_posix,
                line=ln,
                access_kind=access_kind,
            )
        )

    def _record_drizzle_def(
        var_name: str,
        tbl: str,
        val_node: tree_sitter.Node,
        cols: list[str],
        sig: str,
    ) -> None:
        drizzle_tables[var_name] = tbl
        start_ln = val_node.start_point.row + 1
        end_ln = max(start_ln, val_node.end_point.row + 1)
        qname = f"{mod_prefix}.{var_name}"
        defs.append(
            DbTableDef(
                table_name=tbl,
                model_symbol=qname,
                file=file_posix,
                columns=tuple(cols),
                line=start_ln,
                orm="drizzle",
            )
        )
        definitions.append(
            Definition(
                name=var_name,
                qualified_name=qname,
                file=file_posix,
                line_start=start_ln,
                line_end=end_ln,
                kind="db_table",
                signature=sig,
                docstring="",
            )
        )

    def _walk(node: tree_sitter.Node, scope_stack: list[str]) -> None:
        ntype = node.type
        if ntype in (
            "function_declaration",
            "generator_function_declaration",
            "method_definition",
        ):
            name_node = node.child_by_field_name("name")
            next_scope = [*scope_stack, _text(name_node, src_bytes)] if name_node else scope_stack
            for ch in node.children:
                _walk(ch, next_scope)
            return

        if ntype in ("lexical_declaration", "variable_declaration"):
            for ch in node.named_children:
                if ch.type != "variable_declarator":
                    continue
                name_node = ch.child_by_field_name("name")
                val_node = ch.child_by_field_name("value")
                if name_node is None or val_node is None:
                    _walk(ch, scope_stack)
                    continue
                var_name = _text(name_node, src_bytes)
                fn_val = _arrow_or_fn_value(val_node)
                if fn_val is not None and name_node.type == "identifier":
                    _walk(fn_val, [*scope_stack, var_name])
                    continue
                if val_node.type == "call_expression":
                    callee = val_node.child_by_field_name("function")
                    callee_name = _callee(callee, src_bytes) if callee is not None else None
                    short = callee_name.rsplit(".", 1)[-1] if callee_name else ""
                    args = val_node.child_by_field_name("arguments")
                    if short in _DRIZZLE_TABLE_CTORS or callee_name in _DRIZZLE_TABLE_CTORS:
                        tbl = _first_string_arg(args, src_bytes)
                        if tbl:
                            cols: list[str] = []
                            if args is not None:
                                named = [c for c in args.named_children if c.type != ","]
                                if len(named) > 1:
                                    cols = _object_property_keys(named[1], src_bytes)
                            _record_drizzle_def(
                                var_name, tbl, val_node, cols, f'{short}("{tbl}", ...)'
                            )
                    elif callee_name and callee_name.endswith(".table"):
                        tbl = _first_string_arg(args, src_bytes)
                        if tbl and var_name not in drizzle_tables:
                            _record_drizzle_def(
                                var_name, tbl, val_node, [], f'{callee_name}("{tbl}", ...)'
                            )
                _walk(val_node, scope_stack)
            return

        if ntype == "call_expression":
            func = node.child_by_field_name("function")
            args = node.child_by_field_name("arguments")
            ln = node.start_point.row + 1
            caller = _caller(scope_stack)
            callee_name = _callee(func, src_bytes) if func is not None else None
            parts = callee_name.split(".") if callee_name else None
            method = parts[-1] if parts else None
            if method is None and func is not None and func.type == "member_expression":
                prop = func.child_by_field_name("property")
                if prop is not None:
                    method = _text(prop, src_bytes)

            if method in _DRIZZLE_QUERY_METHODS and args is not None:
                for arg in args.named_children:
                    if arg.type == "identifier":
                        tbl_var = _text(arg, src_bytes)
                        target = drizzle_tables.get(tbl_var) or f"sym:{tbl_var}"
                        _add_ref(caller, ln, target, None, "query")
                        break

            if method in ("eq", "ne", "gt", "lt", "and", "or", "not", "set") and args is not None:
                for arg in args.named_children:
                    if arg.type == "member_expression":
                        obj = arg.child_by_field_name("object")
                        prop = arg.child_by_field_name("property")
                        if obj is not None and prop is not None and obj.type == "identifier":
                            obj_name = _text(obj, src_bytes)
                            col_name = _text(prop, src_bytes)
                            target = drizzle_tables.get(obj_name) or f"sym:{obj_name}"
                            _add_ref(caller, ln, target, col_name, "query")

            if parts is not None and len(parts) >= 3:
                delegate, op = parts[-2], parts[-1]
                receiver = ".".join(parts[:-2])
                constructed_client = bool(
                    prisma_client_imported
                    and re.search(
                        rf"\b(?:const|let|var)\s+{re.escape(receiver)}\s*=\s*new\s+PrismaClient\b",
                        source_text,
                    )
                )
                proven_prisma = (receiver == "prisma" and prisma_binding) or (
                    prisma_client_imported and receiver in ("prisma", "this.prisma")
                ) or constructed_client
                if delegate and delegate[:1].islower() and op in _PRISMA_OPS and proven_prisma:
                    _add_ref(caller, ln, f"prisma:{delegate}", None, "query")
                    if args is not None:
                        _prisma_static_cols(
                            args, refs, file_posix, caller, ln, delegate, src_bytes
                        )

            if method in ("query", "raw"):
                val = _first_string_arg(args, src_bytes)
                if val is None and args is not None and args.named_children:
                    arg0 = args.named_children[0]
                    if arg0.type == "template_string" and not any(
                        ch.type == "template_substitution" for ch in arg0.named_children
                    ):
                        val = _strip_quotes(_text(arg0, src_bytes))
                if val is not None:
                    for tbl in extract_sql_table_names(val):
                        _add_ref(caller, ln, tbl, None, "raw_sql")

            tag_args = args.named_children if args is not None else []
            if tag_args and any(a.type == "string_fragment" for a in tag_args):
                last = (callee_name or "").rsplit(".", 1)[-1]
                if last == "sql" or last in _PRISMA_RAW_SAFE:
                    static_text = "".join(
                        _text(a, src_bytes) for a in tag_args if a.type == "string_fragment"
                    )
                    if SQL_DML_DDL_RE.search(static_text):
                        for tbl in extract_sql_table_names(static_text):
                            _add_ref(caller, ln, tbl, None, "raw_sql")

        for ch in node.children:
            _walk(ch, scope_stack)

    _walk(root, [])
    return TsDbExtraction(
        db_table_defs=tuple(defs),
        db_table_refs=tuple(refs),
        definitions=tuple(definitions),
    )
