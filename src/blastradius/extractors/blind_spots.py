"""Pure AST and Tree-sitter detectors for static analysis blind spots."""

from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING

from blastradius.extractors.models import BlindSpot

if TYPE_CHECKING:
    import tree_sitter

_SEVERITY_ORDER: dict[str, int] = {"high": 0, "medium": 1, "low": 2}
_HTTP_CLIENTS: frozenset[str] = frozenset({"requests", "httpx"})
_HTTP_VERBS: frozenset[str] = frozenset({"get", "post", "put", "patch", "delete", "request"})
_SQL_RE = re.compile(r"\b(?:SELECT|INSERT|UPDATE|DELETE|DROP|ALTER)\b", re.IGNORECASE)


def _snippet_at(lines: list[str], line_num: int) -> str:
    if not lines or line_num < 1 or line_num > len(lines):
        return ""
    return lines[line_num - 1].strip()


def _py_expr_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parts: list[str] = []
        cur: ast.expr = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            return ".".join(reversed(parts))
    return None


def _is_dynamic_sql_expr(node: ast.expr) -> bool:
    """Return True if expr looks like dynamic SQL formatting/interpolation."""
    if isinstance(node, ast.JoinedStr):
        text = "".join(
            v.value
            for v in node.values
            if isinstance(v, ast.Constant) and isinstance(v.value, str)
        )
        return bool(_SQL_RE.search(text))
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mod, ast.Add)):
        if isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
            return bool(_SQL_RE.search(node.left.value))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "format" and isinstance(node.func.value, ast.Constant):
            if isinstance(node.func.value.value, str):
                return bool(_SQL_RE.search(node.func.value.value))
    return False


class _PyBlindSpotVisitor(ast.NodeVisitor):
    """AST visitor emitting BlindSpot records for dynamic Python constructs."""

    def __init__(self, file_posix: str, mod_prefix: str, lines: list[str]) -> None:
        self.file = file_posix
        self._mod_prefix = mod_prefix
        self._lines = lines
        self._scope_stack: list[str] = []
        self._kind_stack: list[str] = []
        self._kwarg_names_stack: list[str | None] = [None]
        self._dynamic_scopes: list[set[str]] = [set()]
        self._shadowed_scopes: list[set[str]] = [set()]
        self.spots: list[BlindSpot] = []

    def _is_dynamic_root(self, name: str) -> bool:
        for i in range(len(self._dynamic_scopes) - 1, -1, -1):
            if name in self._dynamic_scopes[i]:
                return True
            if name in self._shadowed_scopes[i]:
                return False
        return False

    @property
    def _enclosing_symbol(self) -> str:
        if self._scope_stack:
            return f"{self._mod_prefix}.{'.'.join(self._scope_stack)}"
        return self._mod_prefix

    def _add_spot(self, line: int, kind: str, severity: str) -> None:
        self.spots.append(
            BlindSpot(
                file=self.file,
                enclosing_symbol=self._enclosing_symbol,
                line=line,
                kind=kind,
                snippet=_snippet_at(self._lines, line),
                severity=severity,
            )
        )

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        pushed_locals = bool(self._kind_stack and self._kind_stack[-1] in ("function", "method"))
        if pushed_locals:
            self._scope_stack.append("<locals>")
        self._scope_stack.append(node.name)
        self._kind_stack.append("class")
        self._kwarg_names_stack.append(None)
        self._dynamic_scopes.append(set())
        self._shadowed_scopes.append(set())
        for stmt in node.body:
            self.visit(stmt)
        self._shadowed_scopes.pop()
        self._dynamic_scopes.pop()
        self._kwarg_names_stack.pop()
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
        pushed_locals = enclosing_kind in ("function", "method")
        if pushed_locals:
            self._scope_stack.append("<locals>")
        self._scope_stack.append(node.name)
        self._kind_stack.append(kind)
        param_names = {
            a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        }
        if node.args.vararg is not None:
            param_names.add(node.args.vararg.arg)
        if node.args.kwarg is not None:
            param_names.add(node.args.kwarg.arg)
        kwarg_name = node.args.kwarg.arg if node.args.kwarg else None
        # Visit decorators/annotations/defaults with kwarg=None so module vars aren't **kwargs.
        self._kwarg_names_stack.append(None)
        self._dynamic_scopes.append(set())
        self._shadowed_scopes.append(set())
        for dec in node.decorator_list:
            self.visit(dec)
        for arg_node in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if arg_node.annotation is not None:
                self.visit(arg_node.annotation)
        for default_expr in (*node.args.defaults, *node.args.kw_defaults):
            if default_expr is not None:
                self.visit(default_expr)
        self._kwarg_names_stack[-1] = kwarg_name
        self._shadowed_scopes[-1].update(param_names)
        for stmt in node.body:
            self.visit(stmt)
        self._shadowed_scopes.pop()
        self._dynamic_scopes.pop()
        self._kwarg_names_stack.pop()
        self._kind_stack.pop()
        self._scope_stack.pop()
        if pushed_locals:
            self._scope_stack.pop()

    def visit_Assign(self, node: ast.Assign) -> None:
        val = node.value
        is_dynamic_assign = False
        if isinstance(val, ast.Call):
            callee = _py_expr_name(val.func) or ""
            short = callee.rsplit(".", 1)[-1]
            is_dynamic_assign = callee in (
                "importlib.import_module",
                "import_module",
            ) or short in ("__import__", "getattr")
        for tgt in node.targets:
            if isinstance(tgt, ast.Name):
                if is_dynamic_assign:
                    self._dynamic_scopes[-1].add(tgt.id)
                    self._shadowed_scopes[-1].discard(tgt.id)
                else:
                    self._dynamic_scopes[-1].discard(tgt.id)
                    self._shadowed_scopes[-1].add(tgt.id)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        callee = _py_expr_name(node.func) or ""
        short = callee.rsplit(".", 1)[-1]

        if short in ("getattr", "setattr", "delattr"):
            self._add_spot(node.lineno, "dynamic_attr", "high")
        elif short in ("eval", "exec"):
            self._add_spot(node.lineno, "dynamic_eval", "high")
        elif callee in ("importlib.import_module", "import_module") or short == "__import__":
            self._add_spot(node.lineno, "dynamic_import", "high")
        elif short in ("Depends", "Security"):
            dep_arg = node.args[0] if node.args else next(
                (kw.value for kw in node.keywords if kw.arg == "dependency"),
                None,
            )
            if isinstance(dep_arg, ast.Call):
                dep_name = _py_expr_name(dep_arg.func)
                root_name = dep_name.split(".", 1)[0] if dep_name else ""
                if dep_name is None or (root_name and self._is_dynamic_root(root_name)):
                    self._add_spot(node.lineno, "unresolved_depends_factory", "medium")

        # **kwargs pass-through inside function accepting **kwargs
        cur_kwarg = self._kwarg_names_stack[-1]
        if cur_kwarg and any(
            kw.arg is None and isinstance(kw.value, ast.Name) and kw.value.id == cur_kwarg
            for kw in node.keywords
        ):
            self._add_spot(node.lineno, "kwargs_passthrough", "medium")

        # Raw SQL interpolation in execute(...) / text(...)
        if short in ("execute", "executemany", "text") and node.args:
            if _is_dynamic_sql_expr(node.args[0]):
                self._add_spot(node.lineno, "raw_sql_interpolation", "high")

        # Computed URLs in requests.<verb> / httpx.<verb>
        if "." in callee:
            recv, meth = callee.rsplit(".", 1)
            if recv.split(".", 1)[0] in _HTTP_CLIENTS and meth.lower() in _HTTP_VERBS:
                url_arg = node.args[1] if (meth.lower() == "request" and len(node.args) > 1) else (
                    node.args[0] if node.args else None
                )
                if url_arg is None:
                    for kw in node.keywords:
                        if kw.arg == "url":
                            url_arg = kw.value
                            break
                if url_arg is not None and not (
                    isinstance(url_arg, ast.Constant) and isinstance(url_arg.value, str)
                ):
                    self._add_spot(node.lineno, "computed_url", "medium")

        self.generic_visit(node)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        if _is_dynamic_sql_expr(node):
            # Avoid duplicate if directly inside .execute(...) already handled
            self._add_spot(node.lineno, "raw_sql_interpolation", "high")
        self.generic_visit(node)


def extract_python_blind_spots(
    tree: ast.Module,
    file_posix: str,
    mod_prefix: str,
    lines: list[str],
) -> tuple[BlindSpot, ...]:
    """Detect Python dynamic dispatch, eval, SQL interpolation, and computed URLs."""
    visitor = _PyBlindSpotVisitor(file_posix=file_posix, mod_prefix=mod_prefix, lines=lines)
    visitor.visit(tree)
    dedup = {
        (s.file, s.enclosing_symbol, s.line, s.kind): s for s in visitor.spots
    }
    ordered = sorted(
        dedup.values(),
        key=lambda s: (
            _SEVERITY_ORDER.get(s.severity, 9),
            s.file,
            s.line,
            s.kind,
            s.enclosing_symbol,
        ),
    )
    return tuple(ordered)


def _ts_text(node: tree_sitter.Node, src_bytes: bytes) -> str:
    return src_bytes[node.start_byte : node.end_byte].decode("utf-8")


def _ts_callee(node: tree_sitter.Node, src_bytes: bytes) -> str | None:
    ntype = node.type
    if ntype in ("identifier", "property_identifier", "import", "this", "super"):
        return _ts_text(node, src_bytes)
    if ntype == "member_expression":
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj is not None and prop is not None:
            left = _ts_callee(obj, src_bytes)
            if left:
                return f"{left}.{_ts_text(prop, src_bytes)}"
    if (
        ntype in ("parenthesized_expression", "await_expression", "non_null_expression")
        and node.named_children
    ):
        return _ts_callee(node.named_children[0], src_bytes)
    return None


def extract_ts_blind_spots(
    root: tree_sitter.Node,
    file_posix: str,
    mod_prefix: str,
    src_bytes: bytes,
    lines: list[str],
) -> tuple[BlindSpot, ...]:
    """Detect TS/TSX `: any`, `as any`, dynamic `import()`, lazy, spreads, and URLs."""
    spots: list[BlindSpot] = []
    dynamic_import_names: set[str] = set()

    for ch in root.named_children:
        if ch.type == "import_statement":
            src_node = ch.child_by_field_name("source")
            src_val = _ts_text(src_node, src_bytes).strip("'\"") if src_node is not None else ""
            if src_val == "next/dynamic":
                clause = next((c for c in ch.named_children if c.type == "import_clause"), None)
                if clause is not None:
                    for sub in clause.named_children:
                        if sub.type == "identifier":
                            dynamic_import_names.add(_ts_text(sub, src_bytes))

    def _enclosing(scope_stack: list[str]) -> str:
        return f"{mod_prefix}.{'.'.join(scope_stack)}" if scope_stack else mod_prefix

    def _add(line: int, kind: str, severity: str, scope_stack: list[str]) -> None:
        spots.append(
            BlindSpot(
                file=file_posix,
                enclosing_symbol=_enclosing(scope_stack),
                line=line,
                kind=kind,
                snippet=_snippet_at(lines, line),
                severity=severity,
            )
        )

    def _walk(
        node: tree_sitter.Node,
        scope_stack: list[str],
        kind_stack: list[str],
    ) -> None:
        ntype = node.type
        if ntype in ("function_declaration", "generator_function_declaration"):
            name_node = node.child_by_field_name("name")
            name = _ts_text(name_node, src_bytes) if name_node is not None else "default"
            pushed_locals = bool(kind_stack and kind_stack[-1] in ("function", "method"))
            next_scope = (
                [*scope_stack, "<locals>", name] if pushed_locals else [*scope_stack, name]
            )
            next_kind = [*kind_stack, "function"]
            for ch in node.children:
                _walk(ch, next_scope, next_kind)
            return

        if ntype in ("class_declaration", "abstract_class_declaration"):
            name_node = node.child_by_field_name("name")
            name = _ts_text(name_node, src_bytes) if name_node is not None else "default"
            pushed_locals = bool(kind_stack and kind_stack[-1] in ("function", "method"))
            next_scope = (
                [*scope_stack, "<locals>", name] if pushed_locals else [*scope_stack, name]
            )
            next_kind = [*kind_stack, "class"]
            for ch in node.children:
                _walk(ch, next_scope, next_kind)
            return

        if ntype == "method_definition":
            name_node = node.child_by_field_name("name")
            name = _ts_text(name_node, src_bytes) if name_node is not None else ""
            if name:
                next_scope = [*scope_stack, name]
                next_kind = [*kind_stack, "method"]
                for ch in node.children:
                    _walk(ch, next_scope, next_kind)
                return

        if ntype == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if (
                name_node is not None
                and name_node.type == "identifier"
                and val_node is not None
                and val_node.type in ("arrow_function", "function_expression")
            ):
                name = _ts_text(name_node, src_bytes)
                pushed_locals = bool(kind_stack and kind_stack[-1] in ("function", "method"))
                next_scope = (
                    [*scope_stack, "<locals>", name] if pushed_locals else [*scope_stack, name]
                )
                next_kind = [*kind_stack, "function"]
                for ch in node.children:
                    _walk(ch, next_scope, next_kind)
                return

        if ntype == "predefined_type" and _ts_text(node, src_bytes) == "any":
            _add(node.start_point.row + 1, "ts_any", "medium", scope_stack)
        elif ntype == "jsx_expression":
            if any(ch.type == "spread_element" for ch in node.named_children):
                _add(node.start_point.row + 1, "jsx_prop_spread", "medium", scope_stack)
        elif ntype == "call_expression":
            fn = node.child_by_field_name("function")
            args = node.child_by_field_name("arguments")
            ln = node.start_point.row + 1
            if fn is not None:
                callee = _ts_callee(fn, src_bytes) or ""
                if fn.type == "import" or callee == "import":
                    if args is not None and args.named_children:
                        arg0 = args.named_children[0]
                        if arg0.type != "string":
                            _add(ln, "dynamic_import", "high", scope_stack)
                    else:
                        _add(ln, "dynamic_import", "high", scope_stack)
                elif callee == "React.lazy" or callee == "lazy" or callee in dynamic_import_names:
                    _add(ln, "dynamic_lazy_component", "medium", scope_stack)
                elif callee in ("fetch", "axios") or (
                    callee.startswith("axios.")
                    and callee.rsplit(".", 1)[-1].lower() in _HTTP_VERBS
                ):
                    if args is not None and args.named_children:
                        arg0 = args.named_children[0]
                        if arg0.type == "template_string":
                            raw_t = _ts_text(arg0, src_bytes).strip("`")
                            if not raw_t.startswith("/"):
                                _add(ln, "computed_url", "medium", scope_stack)
                        elif arg0.type != "string":
                            _add(ln, "computed_url", "medium", scope_stack)

        for ch in node.children:
            _walk(ch, scope_stack, kind_stack)

    _walk(root, [], [])
    dedup = {(s.file, s.enclosing_symbol, s.line, s.kind): s for s in spots}
    ordered = sorted(
        dedup.values(),
        key=lambda s: (
            _SEVERITY_ORDER.get(s.severity, 9),
            s.file,
            s.line,
            s.kind,
            s.enclosing_symbol,
        ),
    )
    return tuple(ordered)
