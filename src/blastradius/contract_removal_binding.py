"""Argument binding, decorator application, and target subexpression helpers."""

from __future__ import annotations

import ast
from typing import Any

from blastradius.contract_removal_lattice import Binding, FnCtx, Val, join_val


def subst_params(v: Val, bound_args: dict[int, Val]) -> Val:
    """Substitute parameter indices in ``v`` with bound argument values."""
    out = Val(is_dep=v.is_dep, has_target=v.has_target, cids=v.cids, refs=v.refs)
    for pi in v.params:
        if pi in bound_args:
            out = join_val(out, bound_args[pi])
    if v.elem is not None:
        out = join_val(out, Val(elem=subst_params(v.elem, bound_args)))
    return out


def bind_call_args(info: Any, arg_vals: list[Val], kw_vals: dict[str, Val]) -> dict[int, Val]:
    """Bind call arguments + parameter defaults to parameter indices."""
    bound: dict[int, Val] = {i: av for i, av in enumerate(arg_vals) if i < len(info.params)}
    for idx, pn in enumerate(info.params):
        if pn in kw_vals:
            bound[idx] = kw_vals[pn]
        elif idx not in bound and idx in info.defaults:
            bound[idx] = info.defaults[idx]
    return bound


def apply_decorators(
    analyzer: Any,
    decs: list[ast.expr],
    target_val: Val,
    env: dict[str, Binding],
    fn_ctx: FnCtx | None,
) -> Val:
    """Evaluate and apply ``@decorator`` expressions right-to-left."""
    cur = target_val
    for dec in reversed(decs):
        dv = analyzer._eval_expr(dec, env, fn_ctx)
        if fn_ctx is None and analyzer._reaches_unbound(dv, env, frozenset()):
            analyzer.issues.add((int(getattr(dec, "lineno", 1)), "ambiguous_execution_order"))
        for cid in dv.cids:
            if (info := analyzer.fn_meta.get(cid)) is not None:
                cur = subst_params(info.ret_val, bind_call_args(info, [cur], {}))
    return cur


def eval_target_subexprs(
    analyzer: Any, tgt: ast.AST, env: dict[str, Binding], fn_ctx: FnCtx | None
) -> None:
    """Evaluate subexpressions inside assignment/delete targets (e.g. ``obj[expr]``)."""
    if isinstance(tgt, ast.Subscript):
        analyzer._eval_expr(tgt.value, env, fn_ctx)
        analyzer._eval_expr(tgt.slice, env, fn_ctx)
    elif isinstance(tgt, ast.Attribute):
        analyzer._eval_expr(tgt.value, env, fn_ctx)
    elif isinstance(tgt, (ast.Tuple, ast.List)):
        for e in tgt.elts:
            eval_target_subexprs(analyzer, e, env, fn_ctx)
    elif isinstance(tgt, ast.Starred):
        eval_target_subexprs(analyzer, tgt.value, env, fn_ctx)
