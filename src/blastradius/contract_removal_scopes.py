"""Binding ambiguity, UnboundLocalError, async mismatch, and header checks."""

from __future__ import annotations

import ast
import builtins
from collections.abc import Iterable

_BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins))


def bound_target_names(node: ast.AST) -> set[str]:
    """Return identifier names bound by an assignment or pattern target."""
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Tuple, ast.List)):
        return set().union(*(bound_target_names(elt) for elt in node.elts))
    if isinstance(node, ast.Starred):
        return bound_target_names(node.value)
    return set()


def _pattern_bound_names(pat: ast.pattern) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(pat):
        if isinstance(sub, (ast.MatchAs, ast.MatchStar)) and sub.name:
            names.add(sub.name)
        elif isinstance(sub, ast.MatchMapping) and sub.rest:
            names.add(sub.rest)
    return names


def _has_namedexpr_binding(node: ast.AST, name: str) -> bool:
    stack: list[ast.AST] = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(cur, ast.NamedExpr) and cur.target.id == name:
            return True
        stack.extend(ast.iter_child_nodes(cur))
    return False


def _stmt_binds_name(stmt: ast.stmt, name: str) -> bool:
    if isinstance(stmt, ast.Assign):
        return any(name in bound_target_names(t) for t in stmt.targets)
    if isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        return name in bound_target_names(stmt.target)
    if isinstance(stmt, (ast.AugAssign, ast.For, ast.AsyncFor)):
        return name in bound_target_names(stmt.target)
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return any(
            item.optional_vars is not None and name in bound_target_names(item.optional_vars)
            for item in stmt.items
        )
    if isinstance(stmt, ast.Delete):
        return any(name in bound_target_names(t) for t in stmt.targets)
    return False


def _compound_child_bodies(node: ast.stmt) -> list[list[ast.stmt]]:
    bodies: list[list[ast.stmt]] = []
    for attr in ("body", "orelse", "finalbody"):
        sub = getattr(node, attr, None)
        if sub:
            bodies.append(list(sub))
    for h in getattr(node, "handlers", ()):
        if h.body:
            bodies.append(list(h.body))
    for c in getattr(node, "cases", ()):
        if c.body:
            bodies.append(list(c.body))
    return bodies


def ambiguous_module_binding(tree: ast.Module, name: str) -> str | None:
    """Return conservative uncertainty reason when ``name`` has ambiguous module binding."""
    if any(
        isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)
        for n in ast.walk(tree)
    ):
        return "star_import"
    top_defs = {
        id(stmt)
        for stmt in tree.body
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == name
    }
    def_count = 0

    def _walk(stmts: list[ast.stmt]) -> str | None:
        nonlocal def_count
        for node in stmts:
            if isinstance(node, ast.Import):
                if any((a.asname or a.name.split(".", 1)[0]) == name for a in node.names):
                    return "unresolved_import"
            elif isinstance(node, ast.ImportFrom):
                if any((a.asname or a.name) == name for a in node.names):
                    return "unresolved_import"
            elif isinstance(node, ast.ClassDef):
                if node.name == name:
                    return "rebound_name"
                if any(
                    isinstance(sub, ast.Global) and name in sub.names
                    for sub in ast.walk(node)
                ):
                    return "rebound_name"
                continue
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name == name:
                    def_count += 1
                    if id(node) not in top_defs or def_count > 1:
                        return "ambiguous_definition"
                if any(isinstance(s, ast.Global) and name in s.names for s in ast.walk(node)):
                    return "rebound_name"
                continue
            elif _stmt_binds_name(node, name) or _has_namedexpr_binding(node, name):
                return "rebound_name"
            elif isinstance(node, ast.Match) and any(
                name in _pattern_bound_names(c.pattern) for c in node.cases
            ):
                return "rebound_name"
            for h in getattr(node, "handlers", ()):
                if h.name == name:
                    return "rebound_name"
            for body in _compound_child_bodies(node):
                if hit := _walk(body):
                    return hit
        return None

    return _walk(list(tree.body))


def _fn_declares_global_or_param(node: ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> bool:
    all_args = (
        *node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
        *(x for x in (node.args.vararg, node.args.kwarg) if x is not None),
    )
    if any(a.arg == name for a in all_args):
        return True
    for st in node.body:
        for sub in ast.walk(st):
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if sub is not st:
                    continue
            if isinstance(sub, (ast.Global, ast.Nonlocal)) and name in sub.names:
                return True
    return False


def _expr_reads_name(node: ast.AST, name: str) -> bool:
    stack: list[ast.AST] = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(cur, ast.Lambda):
            stack.extend((*cur.args.defaults, *(x for x in cur.args.kw_defaults if x)))
            continue
        if isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Load) and cur.id == name:
            return True
        stack.extend(ast.iter_child_nodes(cur))
    return False


def _inner_stmts_bind(stmts: Iterable[ast.stmt], name: str) -> bool:
    for st in stmts:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if st.name == name:
                return True
            continue
        if isinstance(st, ast.Import):
            if any((a.asname or a.name.split(".", 1)[0]) == name for a in st.names):
                return True
        elif isinstance(st, ast.ImportFrom):
            if any((a.asname or a.name) == name for a in st.names):
                return True
        elif _stmt_binds_name(st, name) or _has_namedexpr_binding(st, name):
            return True
        elif isinstance(st, ast.Match) and any(
            name in _pattern_bound_names(c.pattern) for c in st.cases
        ):
            return True
        for h in getattr(st, "handlers", ()):
            if h.name == name:
                return True
        if any(_inner_stmts_bind(b, name) for b in _compound_child_bodies(st)):
            return True
    return False


def find_unbound_local_uses(tree: ast.Module, name: str) -> list[int]:
    """Return line numbers of reads/calls of ``name`` before local binding in functions."""
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if _fn_declares_global_or_param(node, name) or not _inner_stmts_bind(node.body, name):
            continue
        bound = False
        for st in node.body:
            if not bound and _expr_reads_name(st, name):
                lines.append(int(getattr(st, "lineno", 1)))
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if st.name == name:
                    bound = True
            elif isinstance(st, (ast.Assign, ast.AnnAssign)) and _stmt_binds_name(st, name):
                if isinstance(st, ast.Assign) or st.value is not None:
                    bound = True
            elif isinstance(st, (ast.Import, ast.ImportFrom)) and _inner_stmts_bind((st,), name):
                bound = True
            elif not bound and _inner_stmts_bind((st,), name):
                # Conditional, loop, try, with, match, augassign, or delete before bind.
                lines.append(int(getattr(st, "lineno", 1)))
    return sorted(set(lines))


def _header_unresolved_lines(
    node: ast.AST, scope: frozenset[str], out: set[tuple[int, str]], fallback_ln: int
) -> None:
    if isinstance(node, ast.Name):
        if isinstance(node.ctx, ast.Load) and node.id not in scope:
            out.add((int(getattr(node, "lineno", fallback_ln)), "unresolved_header_ref"))
        return
    if isinstance(node, ast.Lambda):
        for e in (*node.args.defaults, *(x for x in node.args.kw_defaults if x)):
            _header_unresolved_lines(e, scope, out, fallback_ln)
        args = {
            a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        } | {x.arg for x in (node.args.vararg, node.args.kwarg) if x is not None}
        _header_unresolved_lines(node.body, scope | args, out, fallback_ln)
        return
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        cs = set(scope)
        for gen in node.generators:
            _header_unresolved_lines(gen.iter, frozenset(cs), out, fallback_ln)
            cs.update(bound_target_names(gen.target))
            for if_n in gen.ifs:
                _header_unresolved_lines(if_n, frozenset(cs), out, fallback_ln)
        for ch in ast.iter_child_nodes(node):
            if ch not in node.generators:
                _header_unresolved_lines(ch, frozenset(cs), out, fallback_ln)
        return
    for ch in ast.iter_child_nodes(node):
        _header_unresolved_lines(ch, scope, out, fallback_ln)


def check_async_and_header_issues(
    tree: ast.Module, name: str, calls: list[ast.Call]
) -> list[tuple[int, str]]:
    """Detect async/await mismatches and unresolved names in ``def name`` headers."""
    def_stmt = next(
        (
            s for s in tree.body
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == name
        ),
        None,
    )
    if def_stmt is None:
        return []
    issues: set[tuple[int, str]] = set()
    is_async = isinstance(def_stmt, ast.AsyncFunctionDef)
    awaited_ids: set[int] = set()
    bare_expr_ids: set[int] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Await) and isinstance(n.value, ast.Call):
            if isinstance(n.value.func, ast.Name) and n.value.func.id == name:
                awaited_ids.add(id(n.value))
        elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Call):
            if isinstance(n.value.func, ast.Name) and n.value.func.id == name:
                bare_expr_ids.add(id(n.value))
    for call in calls:
        ln = int(getattr(call, "lineno", 1))
        if not is_async and id(call) in awaited_ids:
            issues.add((ln, "await_non_async_function"))
        elif is_async and id(call) in bare_expr_ids:
            issues.add((ln, "unawaited_async_call"))

    future_ann = any(
        isinstance(s, ast.ImportFrom) and s.module == "__future__"
        and any(a.name == "annotations" for a in s.names)
        for s in tree.body
    )
    def_idx = tree.body.index(def_stmt)
    prior_bound: set[str] = set(_BUILTIN_NAMES) | {name}
    for st in tree.body[:def_idx]:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            prior_bound.add(st.name)
        elif isinstance(st, (ast.Import, ast.ImportFrom)):
            for a in st.names:
                prior_bound.add(a.asname or a.name.split(".", 1)[0])
        elif isinstance(st, ast.Assign):
            for t in st.targets:
                prior_bound.update(bound_target_names(t))
        elif isinstance(st, ast.AnnAssign):
            prior_bound.update(bound_target_names(st.target))
    header_exprs: list[ast.expr] = [
        *def_stmt.decorator_list, *def_stmt.args.defaults,
        *(x for x in def_stmt.args.kw_defaults if x is not None),
    ]
    if not future_ann:
        all_args = (
            *def_stmt.args.posonlyargs, *def_stmt.args.args, *def_stmt.args.kwonlyargs,
            *(x for x in (def_stmt.args.vararg, def_stmt.args.kwarg) if x is not None),
        )
        header_exprs.extend(a.annotation for a in all_args if a.annotation is not None)
        if def_stmt.returns is not None:
            header_exprs.append(def_stmt.returns)
    frozen_prior = frozenset(prior_bound)
    for expr in header_exprs:
        _header_unresolved_lines(expr, frozen_prior, issues, int(def_stmt.lineno))
    return sorted(issues)
