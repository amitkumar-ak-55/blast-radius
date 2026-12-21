"""Lazy value/expression helpers for Python dependency-flow analysis."""

from __future__ import annotations

import ast
import builtins
from typing import Any

from blastradius.contract_removal_lattice import (
    SAFE,
    Binding,
    FnCtx,
    Val,
    join_val,
)


def is_dict_expr(node: ast.expr) -> bool:
    """Return True for dict literals and ``dict(...)`` calls."""
    if isinstance(node, ast.Dict):
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "dict"
    )


def eval_comp_value(
    analyzer: Any, node: ast.AST, env: dict[str, Binding], fn_ctx: FnCtx | None
) -> None:
    """Evaluate the value expressions of a comprehension summary."""
    if isinstance(node, ast.DictComp):
        analyzer._eval_expr(node.key, env, fn_ctx)
        analyzer._eval_expr(node.value, env, fn_ctx)
    elif isinstance(node, (ast.ListComp, ast.SetComp)):
        analyzer._eval_expr(node.elt, env, fn_ctx)


def eval_dict_method(
    analyzer: Any,
    call: ast.Call,
    attr: str,
    env: dict[str, Binding],
    fn_ctx: FnCtx | None,
) -> Val:
    """Evaluate a read/copy method call on a statically known dict receiver."""
    if not isinstance(call.func, ast.Attribute):
        return SAFE
    recv: Val = analyzer._eval_expr(call.func.value, env, fn_ctx)
    arg_vals = [analyzer._eval_expr(a, env, fn_ctx) for a in call.args]
    kw_vals = {(k.arg or ""): analyzer._eval_expr(k.value, env, fn_ctx) for k in call.keywords}
    base = recv.elem if recv.elem is not None else SAFE
    if attr == "copy":
        return recv
    if attr in ("keys", "values", "items"):
        return Val(elem=base)
    out = base
    for extra in arg_vals[1:]:
        out = join_val(out, extra)
    for kv in kw_vals.values():
        out = join_val(out, kv)
    return out


def reaches_unbound(
    analyzer: Any,
    val: Val,
    env: dict[str, Binding],
    vis: frozenset[str],
    *,
    include_deferred: bool = True,
    bound_args: dict[int, Val] | None = None,
) -> bool:
    """Return True if ``val`` can require the removed target or an unbound ref."""
    effective_args = bound_args or {}
    tb = (b := env.get(analyzer.target_name)) is not None and b.state == "bound"
    if any(
        reaches_unbound(analyzer, effective_args[pi], env, vis, include_deferred=include_deferred)
        for pi in val.params
        if pi in effective_args
    ):
        return True
    if val.is_dep or (val.has_target and not tb):
        return True
    if val.elem is not None and reaches_unbound(
        analyzer, val.elem, env, vis, include_deferred=include_deferred
    ):
        return True
    if val.items is not None and any(
        reaches_unbound(analyzer, i, env, vis, include_deferred=include_deferred,
                        bound_args=effective_args)
        for i in val.items
    ):
        return True
    for ref in val.refs:
        if ref == analyzer.target_name:
            if not tb:
                return True
            continue
        if (rb := env.get(ref)) is not None and (
            rb.state in ("deleted", "maybe_deleted")
            or reaches_unbound(
                analyzer, rb.val, env, vis, include_deferred=include_deferred
            )
        ):
            return True
        if rb is None and ref not in dir(builtins):
            return True
    for cid in val.cids:
        if not include_deferred and cid in analyzer.deferred_cids:
            continue
        if cid in vis:
            continue
        nvis = vis | {cid}
        if (info := analyzer.fn_meta.get(cid)) is not None:
            if info.direct_target_call and not tb:
                return True
            if any(
                reaches_unbound(
                    analyzer, Val(refs=frozenset({r})), env, nvis,
                    include_deferred=include_deferred,
                )
                for r in info.called_refs
            ):
                return True
            if any(
                reaches_unbound(
                    analyzer,
                    effective_args.get(pi, info.defaults.get(pi, SAFE)),
                    env,
                    nvis,
                    include_deferred=include_deferred,
                )
                for pi in info.called_params
            ):
                return True
            for ref, args, keywords in info.called_calls:
                rb = env.get(ref)
                if rb is None:
                    if ref not in dir(builtins):
                        return True
                    continue
                call_args = tuple(_substitute_params(a, effective_args) for a in args)
                call_keywords = {
                    key: _substitute_params(value, effective_args)
                    for key, value in keywords.items()
                }
                for called_cid in rb.val.cids:
                    called_info = analyzer.fn_meta.get(called_cid)
                    if called_info is None:
                        if called_cid in analyzer.class_attrs and class_requires_unbound(
                            analyzer,
                            called_cid,
                            env,
                            nvis,
                            args=call_args,
                            keywords=call_keywords,
                            include_deferred=include_deferred,
                        ):
                            return True
                        continue
                    called_bound = _bind_summary_args(called_info, call_args, call_keywords)
                    if reaches_unbound(
                        analyzer,
                        Val(cids=frozenset({called_cid})),
                        env,
                        nvis,
                        include_deferred=include_deferred,
                        bound_args=called_bound,
                    ):
                        return True
        elif cid in analyzer.class_attrs:
            if class_requires_unbound(
                analyzer, cid, env, nvis, include_deferred=include_deferred
            ):
                return True
    return False


def class_requires_unbound(
    analyzer: Any,
    cid: str,
    env: dict[str, Binding],
    vis: frozenset[str],
    *,
    args: tuple[Val, ...] = (),
    keywords: dict[str, Val] | None = None,
    include_deferred: bool = True,
) -> bool:
    """Check constructor methods using the effective constructor arguments."""
    attrs = analyzer.class_attrs.get(cid)
    if attrs is None:
        return False
    kws = keywords or {}
    for method_name in ("__init__", "__new__"):
        binding = attrs.get(method_name)
        if binding is None:
            continue
        for method_cid in binding.val.cids:
            info = analyzer.fn_meta.get(method_cid)
            if info is None:
                if reaches_unbound(
                    analyzer, binding.val, env, vis, include_deferred=include_deferred
                ):
                    return True
                continue
            bound = _bind_summary_args(info, args, kws, receiver_offset=1)
            if reaches_unbound(
                analyzer,
                Val(cids=frozenset({method_cid})),
                env,
                vis,
                include_deferred=include_deferred,
                bound_args=bound,
            ):
                return True
    return False


def _substitute_params(value: Val, bound_args: dict[int, Val]) -> Val:
    """Substitute caller parameter provenance into a summarized call argument."""
    out = Val(
        is_dep=value.is_dep,
        has_target=value.has_target,
        cids=value.cids,
        refs=value.refs,
        items=value.items,
    )
    for pi in value.params:
        if pi in bound_args:
            out = join_val(out, bound_args[pi])
    if value.elem is not None:
        out = join_val(out, Val(elem=_substitute_params(value.elem, bound_args)))
    return out


def _bind_summary_args(
    info: Any,
    args: tuple[Val, ...],
    keywords: dict[str, Val],
    *,
    receiver_offset: int = 0,
) -> dict[int, Val]:
    """Bind summarized positional and keyword arguments without evaluating code."""
    bound = {
        receiver_offset + i: value
        for i, value in enumerate(args)
        if receiver_offset + i < len(info.params)
    }
    for index, name in enumerate(info.params):
        if name in keywords:
            bound[index] = keywords[name]
        elif index not in bound and index in info.defaults:
            bound[index] = info.defaults[index]
    return bound


def has_own_scope_yield(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True when ``node`` is a generator in its own scope."""
    stack: list[ast.AST] = list(node.body)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(cur, (ast.Yield, ast.YieldFrom)):
            return True
        stack.extend(ast.iter_child_nodes(cur))
    return False


def _has_deferred(analyzer: Any, val: Val) -> bool:
    return any(cid in analyzer.deferred_cids for cid in val.cids)


def deferred_call_value(
    analyzer: Any, cid: str, info: Any, bound_args: dict[int, Val]
) -> Val:
    """Build the lazy result value for a call to generator function ``cid``."""
    extra = SAFE
    for pi in sorted(info.called_params):
        if pi in bound_args:
            extra = join_val(extra, bound_args[pi])
        elif pi in info.defaults:
            extra = join_val(extra, info.defaults[pi])
    return join_val(Val(cids=frozenset({cid})), extra)


def _merge_deferred(
    analyzer: Any, val: Val, fn_ctx: FnCtx, seen: set[str]
) -> None:
    if val.elem is not None:
        _merge_deferred(analyzer, val.elem, fn_ctx, seen)
    if val.items is not None:
        for item in val.items:
            _merge_deferred(analyzer, item, fn_ctx, seen)
    fn_ctx.called_refs.update(val.refs)
    fn_ctx.called_params.update(val.params)
    if val.has_target or val.is_dep:
        fn_ctx.direct_target = True
    for cid in val.cids:
        if cid in seen:
            continue
        seen.add(cid)
        info = analyzer.fn_meta.get(cid)
        if info is None:
            continue
        fn_ctx.called_refs.update(info.called_refs)
        if info.direct_target_call:
            fn_ctx.direct_target = True
        if cid in analyzer.deferred_cids:
            # Bound argument provenance for called parameters is already folded
            # into ``val`` when the deferred result value was constructed.
            continue
        for pi in info.called_params:
            if pi in info.defaults:
                _merge_deferred(analyzer, info.defaults[pi], fn_ctx, seen)


def merge_value_into_context(analyzer: Any, val: Val, fn_ctx: FnCtx) -> None:
    """Fold value requirements into an enclosing function analysis context."""
    _merge_deferred(analyzer, val, fn_ctx, set())


def consume_value(
    analyzer: Any,
    val: Val,
    env: dict[str, Binding],
    ln: int,
    fn_ctx: FnCtx | None,
) -> None:
    """Record deferred body requirements when a lazy value is consumed."""
    if not _has_deferred(analyzer, val):
        return
    if fn_ctx is not None:
        merge_value_into_context(analyzer, val, fn_ctx)
        return
    if not analyzer._reaches_unbound(val, env, frozenset()):
        return
    if not any(existing == ln for existing, _ in analyzer.issues):
        analyzer.issues.add((ln, "ambiguous_execution_order"))
