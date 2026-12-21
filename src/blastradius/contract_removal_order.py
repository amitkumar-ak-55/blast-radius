"""AST execution-order and unshadowed-use helpers for removed Python dependencies."""

from __future__ import annotations

import ast
from collections.abc import Callable

from blastradius.contract_removal_flow import OrderAnalyzer
from blastradius.contract_removal_lattice import Binding
from blastradius.contract_removal_scopes import bound_target_names


def _arg_names(args: ast.arguments) -> set[str]:
    extras = (args.vararg, args.kwarg)
    return {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)} | {
        x.arg for x in extras if x is not None
    }


def fn_header_exprs(
    node: ast.FunctionDef | ast.AsyncFunctionDef, *, check_annotations: bool
) -> list[ast.expr]:
    """Return header expressions evaluated immediately when ``def`` executes."""
    exprs: list[ast.expr] = [
        *node.decorator_list, *node.args.defaults,
        *(x for x in node.args.kw_defaults if x is not None),
    ]
    if not check_annotations:
        return exprs
    all_args = (
        *node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
        *(x for x in (node.args.vararg, node.args.kwarg) if x is not None),
    )
    exprs.extend(a.annotation for a in all_args if a.annotation is not None)
    return [*exprs, node.returns] if node.returns is not None else exprs


def fn_local_scope(
    node: ast.FunctionDef | ast.AsyncFunctionDef, outer: frozenset[str]
) -> frozenset[str]:
    """Return local names bound in ``node``'s parameters or direct top-level body."""
    inner = set(outer) | _arg_names(node.args)
    for stmt in node.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            inner.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                inner.update(bound_target_names(tgt))
        elif isinstance(stmt, ast.AnnAssign):
            inner.update(bound_target_names(stmt.target))
    return frozenset(inner)


def _walk_uses(
    node: ast.AST, scope: frozenset[str], *, target_name: str | None,
    calls_out: list[ast.Call] | None, loads_out: list[int] | None,
    named_calls_out: list[tuple[ast.Call, str, int]] | None,
    immediate_only: bool, check_annotations: bool,
) -> None:
    def _rec(sub: ast.AST, sc: frozenset[str], imm: bool = immediate_only) -> None:
        _walk_uses(
            sub, sc, target_name=target_name, calls_out=calls_out, loads_out=loads_out,
            named_calls_out=named_calls_out, immediate_only=imm,
            check_annotations=check_annotations,
        )

    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Lambda):
            for e in (*node.func.args.defaults, *(x for x in node.func.args.kw_defaults if x)):
                _rec(e, scope)
            _rec(node.func.body, scope | _arg_names(node.func.args))
        elif isinstance(node.func, ast.Name) and node.func.id not in scope:
            if calls_out is not None and node.func.id == target_name:
                calls_out.append(node)
            if named_calls_out is not None:
                named_calls_out.append((node, node.func.id, int(getattr(node, "lineno", 0))))
        elif not isinstance(node.func, ast.Name):
            if named_calls_out is not None:
                named_calls_out.append((node, "", int(getattr(node, "lineno", 0))))
            _rec(node.func, scope)
        for e in (*node.args, *(kw.value for kw in node.keywords)):
            _rec(e, scope)
        return
    if isinstance(node, ast.Name):
        if (
            loads_out is not None and isinstance(node.ctx, ast.Load)
            and node.id == target_name and target_name not in scope
        ):
            loads_out.append(int(getattr(node, "lineno", 0)))
        return
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for e in fn_header_exprs(node, check_annotations=check_annotations):
            _rec(e, scope)
        if not immediate_only:
            inner = fn_local_scope(node, scope)
            for stmt in node.body:
                _rec(stmt, inner, imm=False)
        return
    if isinstance(node, ast.Lambda):
        for e in (*node.args.defaults, *(x for x in node.args.kw_defaults if x)):
            _rec(e, scope)
        if not immediate_only:
            _rec(node.body, scope | _arg_names(node.args), imm=False)
        return
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        cs = set(scope)
        for gen in node.generators:
            _rec(gen.iter, frozenset(cs))
            cs.update(bound_target_names(gen.target))
            for if_n in gen.ifs:
                _rec(if_n, frozenset(cs))
        for ch in ast.iter_child_nodes(node):
            if ch not in node.generators:
                _rec(ch, frozenset(cs))
        return
    for ch in ast.iter_child_nodes(node):
        _rec(ch, scope)


def collect_unshadowed_uses(
    node: ast.AST, target_name: str, local_scope: frozenset[str], calls_out: list[ast.Call],
    loads_out: list[int], *, immediate_only: bool = False, check_annotations: bool = False,
) -> None:
    """Collect calls and Load references to ``target_name`` not shadowed by local scope."""
    _walk_uses(
        node, local_scope, target_name=target_name, calls_out=calls_out, loads_out=loads_out,
        named_calls_out=None, immediate_only=immediate_only, check_annotations=check_annotations,
    )


def _collect_named_calls(
    node: ast.AST, local_scope: frozenset[str], *, immediate_only: bool, check_annotations: bool
) -> list[tuple[ast.Call, str, int]]:
    out: list[tuple[ast.Call, str, int]] = []
    _walk_uses(
        node, local_scope, target_name=None, calls_out=None, loads_out=None,
        named_calls_out=out, immediate_only=immediate_only, check_annotations=check_annotations,
    )
    return out


def pre_def_order_issues(
    tree: ast.Module,
    name: str,
    *,
    binds_fn: Callable[..., tuple[bool, str]] | None = None,
    target_sig: object = None,
) -> list[tuple[int, str]]:
    """Return ``(line, reason)`` for binding-order or alias-provenance violations."""
    future_ann = any(
        isinstance(s, ast.ImportFrom) and s.module == "__future__"
        and any(a.name == "annotations" for a in s.names)
        for s in tree.body
    )
    analyzer = OrderAnalyzer(
        name,
        check_annotations=not future_ann,
        binds_fn=binds_fn,
        target_sig=target_sig,
    )
    env: dict[str, Binding] = {}
    analyzer.process_stmts(tree.body, env)
    return sorted(analyzer.issues)
