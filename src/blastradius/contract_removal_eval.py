"""Expression and call-site evaluator for Python removal flow analysis."""

from __future__ import annotations

import ast
import builtins
from collections.abc import Callable
from typing import Any

from blastradius.contract_removal_binding import (
    bind_call_args,
    subst_params as _subst_params,
)
from blastradius.contract_removal_deferred import (
    class_requires_unbound,
    consume_value,
    deferred_call_value,
    eval_comp_value,
    eval_dict_method,
    is_dict_expr,
)
from blastradius.contract_removal_lattice import (
    DEP,
    SAFE,
    Binding,
    FnCtx,
    Val,
    bind_target,
    join_val,
    static_const_truthiness,
    val_is_safe,
)

_EAGER_HOFS = frozenset({"map", "filter", "sorted", "min", "max", "any", "all", "sum", "reduce"})
_EAGER_CONSUMERS = frozenset(
    {"list", "tuple", "set", "frozenset", "dict", "next", "sum", "min", "max", "any", "all",
     "sorted", "reduce"}
)
_EAGER_METHODS = frozenset(
    {"join", "extend", "update", "difference_update", "intersection_update",
     "symmetric_difference_update"}
)
_BUILTIN_NAMES = frozenset(dir(builtins))
_DICT_METHODS = frozenset({"get", "pop", "setdefault", "keys", "values", "items", "copy"})


def eval_call(
    analyzer: Any,
    node: ast.Call,
    env: dict[str, Binding],
    ln: int,
    fn_ctx: FnCtx | None,
    binds_fn: Callable[..., tuple[bool, str]] | None,
    target_sig: object,
) -> Val:
    """Evaluate ``ast.Call`` and record execution-order or binding issues."""
    if (
        isinstance(node.func, ast.Attribute)
        and node.func.attr in _DICT_METHODS
        and is_dict_expr(node.func.value)
    ):
        return eval_dict_method(analyzer, node, node.func.attr, env, fn_ctx)
    if (
        fn_ctx is None
        and isinstance(node.func, ast.Name)
        and node.func.id == analyzer.target_name
        and node.func.id not in env
    ):
        f_val = DEP
    else:
        f_val = analyzer._eval_expr(node.func, env, fn_ctx)
    arg_vals = [analyzer._eval_expr(a, env, fn_ctx) for a in node.args]
    kw_vals = {(k.arg or ""): analyzer._eval_expr(k.value, env, fn_ctx) for k in node.keywords}
    all_args = [*arg_vals, *kw_vals.values()]
    for av in all_args:
        consume_value(analyzer, av, env, ln, fn_ctx)
    is_hof = isinstance(node.func, ast.Name) and node.func.id in _EAGER_HOFS

    if fn_ctx is not None:
        if f_val.refs:
            fn_ctx.called_calls.extend(
                (ref, tuple(arg_vals), dict(kw_vals)) for ref in sorted(f_val.refs)
            )
        fn_ctx.called_refs.update(f_val.refs)
        fn_ctx.called_params.update(f_val.params)
        if f_val.elem is not None:
            fn_ctx.called_refs.update(f_val.elem.refs)
            fn_ctx.called_params.update(f_val.elem.params)
        if f_val.has_target or f_val.is_dep:
            fn_ctx.direct_target = True
        for cid in f_val.cids:
            if cid in analyzer.deferred_cids:
                continue
            if (info := analyzer.fn_meta.get(cid)) is not None:
                bmap = bind_call_args(info, arg_vals, kw_vals)
                for pi in info.called_params:
                    if pi in bmap:
                        fn_ctx.called_refs.update(bmap[pi].refs)
                        fn_ctx.called_params.update(bmap[pi].params)
                fn_ctx.called_refs.update(info.called_refs)
                if info.direct_target_call:
                    fn_ctx.direct_target = True
        if is_hof:
            for av in all_args:
                fn_ctx.called_refs.update(av.refs)
                fn_ctx.called_params.update(av.params)
    else:
        unbound_call = not f_val.cids and analyzer._reaches_unbound(
            f_val, env, frozenset(), include_deferred=False
        )
        for cid in f_val.cids:
            if (info := analyzer.fn_meta.get(cid)) is not None:
                bmap = bind_call_args(info, arg_vals, kw_vals)
                unbound_call = unbound_call or analyzer._reaches_unbound(
                    Val(cids=frozenset({cid})),
                    env,
                    frozenset(),
                    include_deferred=False,
                    bound_args=bmap,
                )
            elif cid in analyzer.class_attrs:
                unbound_call = unbound_call or class_requires_unbound(
                    analyzer,
                    cid,
                    env,
                    frozenset(),
                    args=tuple(arg_vals),
                    keywords=kw_vals,
                    include_deferred=False,
                )
        if unbound_call:
            is_direct = (
                isinstance(node.func, ast.Name) and node.func.id == analyzer.target_name
            ) or isinstance(node.func, ast.Lambda)
            analyzer.issues.add(
                (ln, "call_before_definition" if is_direct else "ambiguous_execution_order")
            )
        elif (
            f_val.has_target
            and target_sig is not None
            and binds_fn is not None
            and not (isinstance(node.func, ast.Name) and node.func.id == analyzer.target_name)
        ):
            if any(isinstance(a, ast.Starred) for a in node.args) or any(
                k.arg is None for k in node.keywords
            ):
                analyzer.issues.add((ln, "call_unpacking"))
            else:
                kws = tuple(k.arg for k in node.keywords if k.arg is not None)
                ok, err = binds_fn(target_sig, len(node.args), kws)
                if not ok:
                    analyzer.issues.add((ln, err))
        if is_hof and any(
            analyzer._reaches_unbound(av, env, frozenset(), include_deferred=False)
            for av in all_args
        ):
            analyzer.issues.add((ln, "call_before_definition"))
        for cid in f_val.cids:
            if cid in analyzer.deferred_cids:
                continue
            if (info := analyzer.fn_meta.get(cid)) is None:
                continue
            bmap = bind_call_args(info, arg_vals, kw_vals)
            if any(
                pi in bmap and analyzer._reaches_unbound(bmap[pi], env, frozenset())
                for pi in info.called_params
            ):
                analyzer.issues.add((ln, "ambiguous_execution_order"))

    ret, handled = SAFE, False
    for cid in f_val.cids:
        if (info := analyzer.fn_meta.get(cid)) is not None:
            bmap = bind_call_args(info, arg_vals, kw_vals)
            if cid in analyzer.deferred_cids:
                base = deferred_call_value(analyzer, cid, info, bmap)
                ret = join_val(ret, base)
            else:
                ret = join_val(ret, _subst_params(info.ret_val, bmap))
            handled = True
    if not handled:
        taint = f_val.elem if f_val.elem is not None else (
            Val(is_dep=f_val.is_dep, has_target=f_val.has_target)
            if (f_val.is_dep or f_val.has_target)
            else SAFE
        )
        for av in all_args:
            if not val_is_safe(av):
                taint = join_val(taint, av)
        if not val_is_safe(taint):
            ret = Val(elem=taint)
    return ret


def eval_expr(
    analyzer: Any, node: ast.AST, env: dict[str, Binding], fn_ctx: FnCtx | None = None
) -> Val:
    """Evaluate a Python expression left-to-right under ``env``."""
    ln = int(getattr(node, "lineno", 1))
    if isinstance(node, ast.Name):
        if not isinstance(node.ctx, ast.Load):
            return SAFE
        nm = node.id
        if (b := env.get(nm)) is not None:
            if b.state in ("deleted", "maybe_deleted"):
                if fn_ctx is None:
                    analyzer.issues.add((ln, "deleted_reference"))
                else:
                    fn_ctx.direct_target = True
                return DEP
            if b.state == "maybe_unbound" and fn_ctx is None and (
                b.val.has_target or analyzer._reaches_unbound(b.val, env, frozenset())
            ):
                analyzer.issues.add((ln, "ambiguous_execution_order"))
            return b.val
        if fn_ctx is not None:
            return SAFE if nm in fn_ctx.local_names else Val(refs=frozenset({nm}))
        if nm == analyzer.target_name:
            analyzer.issues.add((ln, "reference_before_definition"))
            return DEP
        return SAFE if nm in _BUILTIN_NAMES else DEP
    if isinstance(node, ast.Constant):
        return SAFE
    if isinstance(node, ast.NamedExpr):
        v = eval_expr(analyzer, node.value, env, fn_ctx)
        env[node.target.id] = Binding("bound", v)
        return v
    if isinstance(node, ast.BoolOp):
        out = SAFE
        is_and = isinstance(node.op, ast.And)
        for vn in node.values:
            out = join_val(out, eval_expr(analyzer, vn, env, fn_ctx))
            tv = static_const_truthiness(vn)
            if (is_and and tv is False) or (not is_and and tv is True):
                break
        return out
    if isinstance(node, ast.IfExp):
        eval_expr(analyzer, node.test, env, fn_ctx)
        tv = static_const_truthiness(node.test)
        if tv is True:
            return eval_expr(analyzer, node.body, env, fn_ctx)
        if tv is False:
            return eval_expr(analyzer, node.orelse, env, fn_ctx)
        return join_val(
            eval_expr(analyzer, node.body, env, fn_ctx),
            eval_expr(analyzer, node.orelse, env, fn_ctx),
        )
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        ivs = tuple(eval_expr(analyzer, e, env, fn_ctx) for e in node.elts)
        el = SAFE
        for iv in ivs:
            el = join_val(el, iv)
        return Val(elem=el, items=ivs if isinstance(node, (ast.List, ast.Tuple)) else None)
    if isinstance(node, ast.Dict):
        el = SAFE
        for kn in node.keys:
            if kn is not None:
                el = join_val(el, eval_expr(analyzer, kn, env, fn_ctx))
        for vn in node.values:
            el = join_val(el, eval_expr(analyzer, vn, env, fn_ctx))
        return Val(elem=el)
    if isinstance(node, ast.Subscript):
        vv = eval_expr(analyzer, node.value, env, fn_ctx)
        sv = eval_expr(analyzer, node.slice, env, fn_ctx)
        if (
            isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int)
            and vv.items is not None and -len(vv.items) <= node.slice.value < len(vv.items)
        ):
            return vv.items[node.slice.value]
        return vv.elem if vv.elem is not None else (
            DEP if (vv.is_dep or not val_is_safe(sv)) else SAFE
        )
    if isinstance(node, ast.Attribute):
        vv = eval_expr(analyzer, node.value, env, fn_ctx)
        for cid in vv.cids:
            ca: dict[str, Binding] | None = analyzer.class_attrs.get(cid)
            if ca is not None and (ab := ca.get(node.attr)) is not None:
                return ab.val
        return vv.elem if vv.elem is not None else (
            Val(elem=vv) if (vv.refs or vv.cids) else (DEP if vv.is_dep else SAFE)
        )
    if isinstance(node, ast.Call):
        return eval_call(analyzer, node, env, ln, fn_ctx, analyzer._binds_fn, analyzer._target_sig)
    if isinstance(node, ast.Lambda):
        lv: Val = analyzer._register_fn(node, env)
        return lv
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp)):
        ce = dict(env)
        for gen in node.generators:
            iv = eval_expr(analyzer, gen.iter, ce, fn_ctx)
            consume_value(analyzer, iv, ce, ln, fn_ctx)
            bind_target(gen.target, iv.elem or SAFE, ce)
            for ifn in gen.ifs:
                eval_expr(analyzer, ifn, ce, fn_ctx)
                if static_const_truthiness(ifn) is False:
                    return SAFE
        eval_comp_value(analyzer, node, ce, fn_ctx)
        return SAFE
    if isinstance(node, ast.GeneratorExp):
        generated: Val = analyzer._register_genexpr(node, env, fn_ctx)
        return generated
    if isinstance(node, ast.YieldFrom):
        val = eval_expr(analyzer, node.value, env, fn_ctx)
        consume_value(analyzer, val, env, ln, fn_ctx)
        return SAFE
    all_safe = all(
        val_is_safe(eval_expr(analyzer, ch, env, fn_ctx)) for ch in ast.iter_child_nodes(node)
    )
    return SAFE if all_safe else DEP
