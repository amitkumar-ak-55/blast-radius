"""Pure AST extractor for SQLAlchemy models/tables, Alembic migrations, and queries.

Extracts ``DbTableDef`` and ``DbTableRef`` records from one Python file's AST.
Cross-file linking is deferred to
:func:`blastradius.extractors.db_resolver.resolve_db_contracts`.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

from blastradius.extractors.blind_spots import _is_dynamic_sql_expr
from blastradius.extractors.db_alembic_helpers import (
    ALEMBIC_COLUMN_METHODS,
    ALEMBIC_EXTRA_METHODS,
    ALEMBIC_INDEX_METHODS,
    ALEMBIC_TABLE_METHODS,
    extract_alembic_refs,
)
from blastradius.extractors.db_sql_helpers import (
    RAW_SQL_SINKS,
    ast_const_str,
    ast_expr_name,
    ast_kw_node,
    extract_column_call_names,
    extract_sa_columns,
    extract_sql_table_names,
    has_sa_class_markers,
    is_column_call,
    resolve_sa_table_name,
)
from blastradius.extractors.models import (
    BlindSpot,
    DbTableDef,
    DbTableRef,
    finalize_blind_spots,
)
from blastradius.indexer import Definition

_SQL_QUERY_CONSTRUCTS: frozenset[str] = frozenset({"select", "update", "delete", "insert"})
_SKIP_ATTR_NAMES: frozenset[str] = frozenset({
    "metadata",
    "registry",
    "mro",
    "c",
    "query",
    "model_fields",
    "__table__",
    "__tablename__",
})


@dataclass(frozen=True)
class SqlAlchemyDbExtraction:
    """Extraction bundle returned by :func:`extract_sqlalchemy_db`."""

    db_table_defs: tuple[DbTableDef, ...] = ()
    db_table_refs: tuple[DbTableRef, ...] = ()
    definitions: tuple[Definition, ...] = ()
    blind_spots: tuple[BlindSpot, ...] = ()


class _SqlAlchemyVisitor(ast.NodeVisitor):
    """AST visitor extracting SQLAlchemy defs/queries, Alembic migrations, and raw SQL."""

    def __init__(self, file_posix: str, mod_prefix: str, lines: list[str]) -> None:
        self.file = file_posix
        self._mod_prefix = mod_prefix
        self._lines = lines
        self._scope_stack: list[str] = []
        self._kind_stack: list[str] = []
        self._local_types_stack: list[dict[str, str]] = [{}]
        self._sqlalchemy_imported = False
        self._construct_names: set[str] = set()
        self._call_func_ids: set[int] = set()
        self.defs: list[DbTableDef] = []
        self.refs: list[DbTableRef] = []
        self.definitions: list[Definition] = []
        self.spots: list[BlindSpot] = []

    @property
    def _current_scope(self) -> str:
        return ".".join(self._scope_stack)

    def _enclosing_symbol(self) -> str:
        if self._current_scope:
            return f"{self._mod_prefix}.{self._current_scope}"
        return self._mod_prefix

    def _qualify(self, name: str) -> str:
        if self._scope_stack:
            parent_kind = self._kind_stack[-1] if self._kind_stack else None
            if parent_kind in ("function", "method"):
                return f"{self._mod_prefix}.{'.'.join(self._scope_stack)}.<locals>.{name}"
            return f"{self._mod_prefix}.{'.'.join(self._scope_stack)}.{name}"
        return f"{self._mod_prefix}.{name}"

    def _add_ref(
        self,
        table_name: str,
        column_name: str | None,
        line: int,
        access_kind: str,
    ) -> None:
        self.refs.append(
            DbTableRef(
                table_name=table_name,
                column_name=column_name,
                caller_symbol=self._enclosing_symbol(),
                file=self.file,
                line=line,
                access_kind=access_kind,
            )
        )

    def _add_spot(self, line: int, kind: str, severity: str) -> None:
        snippet = self._lines[line - 1] if 1 <= line <= len(self._lines) else ""
        self.spots.append(
            BlindSpot(
                file=self.file,
                enclosing_symbol=self._enclosing_symbol(),
                line=line,
                snippet=snippet,
                kind=kind,
                severity=severity,
            )
        )

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            root = alias.name.split(".")[0]
            if root in ("sqlalchemy", "sqlmodel"):
                self._sqlalchemy_imported = True
                self._construct_names.add(alias.asname or root)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        root = module.split(".")[0]
        if root in ("sqlalchemy", "sqlmodel"):
            self._sqlalchemy_imported = True
        for alias in node.names:
            if module in ("sqlalchemy", "sqlalchemy.orm", "sqlalchemy.sql", "sqlmodel") or (
                alias.name in ("select", "update", "delete", "insert", "text", "Table")
            ):
                self._construct_names.add(alias.asname or alias.name)
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        has_markers = has_sa_class_markers(node)
        table_name, is_dynamic = resolve_sa_table_name(node, has_markers)
        if is_dynamic:
            self._add_spot(node.lineno, "dynamic_db_table", "medium")
        elif table_name is not None:
            self.defs.append(
                DbTableDef(
                    table_name=table_name,
                    model_symbol=self._qualify(node.name),
                    file=self.file,
                    columns=tuple(extract_sa_columns(node)),
                    line=node.lineno,
                    orm="sqlalchemy",
                )
            )

        pushed_locals = bool(self._kind_stack and self._kind_stack[-1] in ("function", "method"))
        if pushed_locals:
            self._scope_stack.append("<locals>")
        self._scope_stack.append(node.name)
        self._kind_stack.append("class")
        self._local_types_stack.append({})
        for stmt in node.body:
            self.visit(stmt)
        self._local_types_stack.pop()
        self._kind_stack.pop()
        self._scope_stack.pop()
        if pushed_locals:
            self._scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        enclosing_kind = self._kind_stack[-1] if self._kind_stack else None
        kind = "method" if enclosing_kind == "class" else "function"
        pushed = enclosing_kind in ("function", "method")
        if pushed:
            self._scope_stack.append("<locals>")
        self._scope_stack.append(node.name)
        self._kind_stack.append(kind)
        local_types: dict[str, str] = {}
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if arg.annotation is not None:
                ann = ast_expr_name(arg.annotation)
                if ann:
                    local_types[arg.arg] = ann
        self._local_types_stack.append(local_types)
        for stmt in node.body:
            self.visit(stmt)
        self._local_types_stack.pop()
        self._kind_stack.pop()
        self._scope_stack.pop()
        if pushed:
            self._scope_stack.pop()

    def _maybe_record_core_table(
        self, targets: list[ast.expr], value: ast.expr | None, line: int
    ) -> None:
        if not is_column_call(value, ("Table",)):
            return
        assert isinstance(value, ast.Call)
        has_col_arg = any(is_column_call(a, ("Column",)) for a in value.args[1:])
        if not (self._sqlalchemy_imported or has_col_arg):
            return
        tbl_expr = value.args[0] if value.args else ast_kw_node(value, "name")
        tbl_name = ast_const_str(tbl_expr) if tbl_expr is not None else None
        if not tbl_name or not tbl_name.strip():
            return
        cols: list[str] = []
        for arg in value.args[1:]:
            if is_column_call(arg, ("Column",)):
                assert isinstance(arg, ast.Call)
                for col_item in extract_column_call_names(arg):
                    if col_item not in cols:
                        cols.append(col_item)
        for tgt in targets:
            if not isinstance(tgt, ast.Name):
                continue
            qname = self._qualify(tgt.id)
            self.defs.append(
                DbTableDef(
                    table_name=tbl_name.strip(),
                    model_symbol=qname,
                    file=self.file,
                    columns=tuple(cols),
                    line=line,
                    orm="sqlalchemy",
                )
            )
            self.definitions.append(
                Definition(
                    name=tgt.id,
                    qualified_name=qname,
                    file=self.file,
                    line_start=line,
                    line_end=getattr(value, "end_lineno", None) or line,
                    kind="db_table",
                    signature=f'Table("{tbl_name.strip()}", ...)',
                    docstring="",
                )
            )

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name):
            ann = ast_expr_name(node.annotation)
            if ann:
                self._local_types_stack[-1][node.target.id] = ann
            self._maybe_record_core_table([node.target], node.value, node.lineno)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        self._maybe_record_core_table(node.targets, node.value, node.lineno)
        if isinstance(node.value, ast.Call):
            callee = ast_expr_name(node.value.func)
            if callee and not is_column_call(node.value, ("select", "update", "delete", "insert")):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self._local_types_stack[-1][target.id] = callee
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if (
            id(node) not in self._call_func_ids
            and isinstance(node.value, ast.Name)
            and node.attr == "query"
            and node.value.id[:1].isupper()
        ):
            self._add_ref(f"sym:{node.value.id}", None, node.lineno, "query")
        elif (
            self._scope_stack
            and id(node) not in self._call_func_ids
            and isinstance(node.value, ast.Name)
            and node.attr not in _SKIP_ATTR_NAMES
            and not node.attr.startswith("_")
        ):
            var_name = node.value.id
            recv_type = self._local_types_stack[-1].get(var_name, "")
            target_sym = recv_type if recv_type else (var_name if var_name[:1].isupper() else "")
            if target_sym:
                self._add_ref(f"sym:{target_sym}", node.attr, node.lineno, "query")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        self._call_func_ids.add(id(node.func))
        raw = ast_expr_name(node.func)
        if raw is None:
            self.generic_visit(node)
            return
        short = raw.rsplit(".", 1)[-1]
        head = raw.split(".", 1)[0] if "." in raw else ""

        if head == "op" or raw.startswith("alembic.op."):
            if short == "execute":
                self._handle_raw_sql_sink(node, node.lineno)
            elif short in (
                ALEMBIC_TABLE_METHODS
                | ALEMBIC_COLUMN_METHODS
                | ALEMBIC_INDEX_METHODS
                | ALEMBIC_EXTRA_METHODS
            ):
                self.refs.extend(
                    extract_alembic_refs(node, short, self.file, self._enclosing_symbol())
                )
            self.generic_visit(node)
            return

        if short in _SQL_QUERY_CONSTRUCTS and (
            self._sqlalchemy_imported or head in self._construct_names or head == "sqlalchemy"
        ):
            for arg in node.args:
                if isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name):
                    self._add_ref(f"sym:{arg.value.id}.{arg.attr}", None, node.lineno, "query")
                else:
                    expr = ast_expr_name(arg)
                    if expr and expr[:1].isupper():
                        self._add_ref(f"sym:{expr}", None, node.lineno, "query")
            self.generic_visit(node)
            return

        if "." in raw and short in ("query", "get") and node.args:
            for arg in node.args[:1] if short == "get" else node.args:
                if isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name):
                    self._add_ref(f"sym:{arg.value.id}.{arg.attr}", None, node.lineno, "query")
                else:
                    expr = ast_expr_name(arg)
                    if expr and expr.rsplit(".", 1)[-1][:1].isupper():
                        self._add_ref(f"sym:{expr}", None, node.lineno, "query")
            self.generic_visit(node)
            return

        if self._is_raw_sink(raw):
            self._handle_raw_sql_sink(node, node.lineno)
        self.generic_visit(node)

    def _is_raw_sink(self, raw: str) -> bool:
        if raw in ("sa.text", "sqlalchemy.text"):
            return True
        short = raw.rsplit(".", 1)[-1]
        if short in RAW_SQL_SINKS:
            return short != "text" or self._sqlalchemy_imported or raw == "text"
        return False

    def _handle_raw_sql_sink(self, node: ast.Call, line: int) -> None:
        expr = (
            ast_kw_node(node, "statement")
            or ast_kw_node(node, "sqltext")
            or (node.args[0] if node.args else None)
        )
        if expr is None:
            return
        if _is_dynamic_sql_expr(expr):
            self._add_spot(line, "raw_sql_interpolation", "high")
            return
        stmt = ast_const_str(expr)
        if stmt is None:
            return
        for table_name in extract_sql_table_names(stmt):
            self._add_ref(table_name, None, line, "raw_sql")


def extract_sqlalchemy_db(
    tree: ast.Module,
    file_posix: str,
    mod_prefix: str,
    lines: list[str],
) -> SqlAlchemyDbExtraction:
    """Extract SQLAlchemy models/Core tables, Alembic migrations, and raw SQL refs."""
    visitor = _SqlAlchemyVisitor(file_posix=file_posix, mod_prefix=mod_prefix, lines=lines)
    visitor.visit(tree)
    return SqlAlchemyDbExtraction(
        db_table_defs=tuple(visitor.defs),
        db_table_refs=tuple(visitor.refs),
        definitions=tuple(visitor.definitions),
        blind_spots=finalize_blind_spots(visitor.spots),
    )
