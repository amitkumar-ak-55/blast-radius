"""Pure AST and Tree-sitter detectors for static analysis blind spots."""

from __future__ import annotations

import ast
import re

from blastradius.extractors.blind_spots_ts import extract_ts_blind_spots
from blastradius.extractors.models import (
    HTTP_VERBS,
    BlindSpot,
    finalize_blind_spots,
    line_snippet,
)

__all__ = ["extract_python_blind_spots", "extract_ts_blind_spots"]

_HTTP_CLIENTS: frozenset[str] = frozenset({"requests", "httpx"})
_HTTP_VERBS = HTTP_VERBS
_SQL_RE = re.compile(r"\b(?:SELECT|INSERT|UPDATE|DELETE|DROP|ALTER)\b", re.IGNORECASE)
_snippet_at = line_snippet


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

        # Raw SQL interpolation in execute(...) / text(...) / exec_driver_sql(...)
        if short in ("execute", "executemany", "text", "exec_driver_sql") and node.args:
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
    return finalize_blind_spots(visitor.spots)
