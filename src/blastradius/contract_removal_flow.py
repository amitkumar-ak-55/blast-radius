"""Sequential module & statement execution-order analyzer for Python removal."""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass

from blastradius.contract_removal_deferred import (
    consume_value,
    has_own_scope_yield,
    merge_value_into_context,
    reaches_unbound,
)
from blastradius.contract_removal_binding import (
    apply_decorators,
    eval_target_subexprs,
)
from blastradius.contract_removal_eval import eval_expr
from blastradius.contract_removal_lattice import (
    DEP,
    SAFE,
    TARGET,
    Binding,
    FnCtx,
    Val,
    bind_target,
    join_val,
    merge_envs,
    pattern_bound_names,
    static_const_truthiness,
    val_is_safe,
)
from blastradius.contract_removal_scopes import bound_target_names


@dataclass(frozen=True)
class FnInfo:
    """Summary of a local function/lambda body for interprocedural binding checks."""

    params: tuple[str, ...]
    defaults: dict[int, Val]
    called_refs: frozenset[str]
    called_params: frozenset[int]
    called_calls: tuple[tuple[str, tuple[Val, ...], dict[str, Val]], ...]
    ret_val: Val
    direct_target_call: bool


class OrderAnalyzer:
    """Sequential positive-proof execution-order and alias tracker."""

    def __init__(
        self,
        target_name: str,
        *,
        check_annotations: bool,
        binds_fn: Callable[..., tuple[bool, str]] | None = None,
        target_sig: object = None,
    ) -> None:
        self.target_name = target_name
        self.check_annotations = check_annotations
        self._binds_fn = binds_fn
        self._target_sig = target_sig
        self.issues: set[tuple[int, str]] = set()
        self.fn_meta: dict[str, FnInfo] = {}
        self.class_attrs: dict[str, dict[str, Binding]] = {}
        self.deferred_cids: set[str] = set()
        self._next_id = 0

    def _new_id(self, prefix: str) -> str:
        cid = f"{prefix}{self._next_id}"
        self._next_id += 1
        return cid

    def _reaches_unbound(
        self,
        val: Val,
        env: dict[str, Binding],
        vis: frozenset[str],
        *,
        include_deferred: bool = True,
        bound_args: dict[int, Val] | None = None,
    ) -> bool:
        return reaches_unbound(
            self, val, env, vis, include_deferred=include_deferred,
            bound_args=bound_args,
        )

    def _eval_expr(
        self, node: ast.AST, env: dict[str, Binding], fn_ctx: FnCtx | None = None
    ) -> Val:
        return eval_expr(self, node, env, fn_ctx)

    def _register_fn(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda, env: dict[str, Binding]
    ) -> Val:
        cid = self._new_id("fn")
        pos_names = [a.arg for a in (*node.args.posonlyargs, *node.args.args)]
        n_pos, defaults = len(pos_names), {}
        for i, de in enumerate(node.args.defaults):
            defaults[n_pos - len(node.args.defaults) + i] = self._eval_expr(de, env)
        kw_names = [a.arg for a in node.args.kwonlyargs]
        for j, kde in enumerate(node.args.kw_defaults):
            if kde is not None:
                defaults[n_pos + j] = self._eval_expr(kde, env)
        all_params = tuple([*pos_names, *kw_names])
        if self.check_annotations and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                if a.annotation is not None:
                    self._eval_expr(a.annotation, env)
            if node.returns is not None:
                self._eval_expr(node.returns, env)
        local_names = set(all_params) | {
            x.arg for x in (node.args.vararg, node.args.kwarg) if x is not None
        }
        fn_env = {
            pn: Binding("bound", Val(params=frozenset({i}))) for i, pn in enumerate(all_params)
        }
        stmts: list[ast.stmt] = (
            [ast.Return(value=node.body)] if isinstance(node, ast.Lambda) else list(node.body)
        )
        ctx = FnCtx(local_names=local_names)
        self.process_stmts(stmts, fn_env, ctx)
        self.fn_meta[cid] = FnInfo(
            params=all_params, defaults=defaults, called_refs=frozenset(ctx.called_refs),
            called_params=frozenset(ctx.called_params), called_calls=tuple(ctx.called_calls),
            ret_val=ctx.ret_val,
            direct_target_call=ctx.direct_target,
        )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and has_own_scope_yield(node):
            self.deferred_cids.add(cid)
        return Val(cids=frozenset({cid}))

    def _register_genexpr(
        self, node: ast.GeneratorExp, env: dict[str, Binding], outer_ctx: FnCtx | None
    ) -> Val:
        cid = self._new_id("gen")
        first = node.generators[0]
        iv = self._eval_expr(first.iter, env, outer_ctx)
        if outer_ctx is not None:
            outer_ctx.called_refs.update(iv.refs)
            outer_ctx.called_params.update(iv.params)
            if iv.has_target or iv.is_dep:
                outer_ctx.direct_target = True
        ce = dict(env)
        ctx = FnCtx(local_names=set())
        merge_value_into_context(self, iv, ctx)
        stopped = False
        for gi, gen in enumerate(node.generators):
            if gi:
                iv = eval_expr(self, gen.iter, ce, ctx)
                merge_value_into_context(self, iv, ctx)
            ctx.local_names.update(bound_target_names(gen.target))
            bind_target(gen.target, iv.elem if iv.elem is not None else SAFE, ce)
            for ifn in gen.ifs:
                fv = eval_expr(self, ifn, ce, ctx)
                merge_value_into_context(self, fv, ctx)
                if static_const_truthiness(ifn) is False:
                    stopped = True
                    break
            if stopped:
                break
        ev = SAFE if stopped else eval_expr(self, node.elt, ce, ctx)
        if not stopped:
            merge_value_into_context(self, ev, ctx)
        self.fn_meta[cid] = FnInfo(
            params=(), defaults={}, called_refs=frozenset(ctx.called_refs),
            called_params=frozenset(ctx.called_params), called_calls=tuple(ctx.called_calls),
            ret_val=ev,
            direct_target_call=ctx.direct_target,
        )
        self.deferred_cids.add(cid)
        return Val(cids=frozenset({cid}))

    def process_stmts(
        self, stmts: list[ast.stmt], env: dict[str, Binding], fn_ctx: FnCtx | None = None
    ) -> None:
        """Process statements sequentially, tracking bindings and immediate calls."""
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fv = self._register_fn(stmt, env)
                if stmt.decorator_list:
                    fv = apply_decorators(self, stmt.decorator_list, fv, env, fn_ctx)
                if fn_ctx is None and stmt.name == self.target_name:
                    env[stmt.name] = Binding("bound", TARGET)
                else:
                    if fn_ctx is not None:
                        fn_ctx.local_names.add(stmt.name)
                    env[stmt.name] = Binding("bound", fv)
            elif isinstance(stmt, ast.ClassDef):
                for b in (*stmt.bases, *(kw.value for kw in stmt.keywords)):
                    self._eval_expr(b, env, fn_ctx)
                cls_id, cls_env = self._new_id("cls"), dict(env)
                self.process_stmts(stmt.body, cls_env, None)
                self.class_attrs[cls_id] = cls_env
                cv = Val(cids=frozenset({cls_id}))
                if stmt.decorator_list:
                    cv = apply_decorators(self, stmt.decorator_list, cv, env, fn_ctx)
                if fn_ctx is not None:
                    fn_ctx.local_names.add(stmt.name)
                env[stmt.name] = Binding("bound", cv)
            elif isinstance(stmt, ast.Return) and stmt.value is not None:
                rv = self._eval_expr(stmt.value, env, fn_ctx)
                if fn_ctx is not None:
                    fn_ctx.ret_val = join_val(fn_ctx.ret_val, rv)
            elif isinstance(stmt, ast.Assign):
                rhs = self._eval_expr(stmt.value, env, fn_ctx)
                for tgt in stmt.targets:
                    if isinstance(tgt, (ast.Tuple, ast.List)):
                        consume_value(
                            self, rhs, env, int(getattr(stmt, "lineno", 1)), fn_ctx
                        )
                    eval_target_subexprs(self, tgt, env, fn_ctx)
                    if fn_ctx is not None:
                        fn_ctx.local_names.update(bound_target_names(tgt))
                    bind_target(tgt, rhs, env)
            elif isinstance(stmt, ast.AnnAssign):
                if self.check_annotations:
                    self._eval_expr(stmt.annotation, env, fn_ctx)
                eval_target_subexprs(self, stmt.target, env, fn_ctx)
                if stmt.value is not None:
                    rhs = self._eval_expr(stmt.value, env, fn_ctx)
                    if fn_ctx is not None:
                        fn_ctx.local_names.update(bound_target_names(stmt.target))
                    bind_target(stmt.target, rhs, env)
            elif isinstance(stmt, ast.AugAssign):
                eval_target_subexprs(self, stmt.target, env, fn_ctx)
                rhs = self._eval_expr(stmt.value, env, fn_ctx)
                bind_target(stmt.target, DEP if not val_is_safe(rhs) else SAFE, env)
            elif isinstance(stmt, ast.Delete):
                for tgt in stmt.targets:
                    eval_target_subexprs(self, tgt, env, fn_ctx)
                    for nm in bound_target_names(tgt):
                        env[nm] = Binding("deleted", SAFE)
            elif isinstance(stmt, (ast.If, ast.While)):
                self._eval_expr(stmt.test, env, fn_ctx)
                tv = static_const_truthiness(stmt.test)
                if isinstance(stmt, ast.If):
                    if tv is True:
                        self.process_stmts(stmt.body, env, fn_ctx)
                    elif tv is False:
                        self.process_stmts(stmt.orelse, env, fn_ctx)
                    else:
                        te, ee = dict(env), dict(env)
                        self.process_stmts(stmt.body, te, fn_ctx)
                        self.process_stmts(stmt.orelse, ee, fn_ctx)
                        env.clear()
                        env.update(merge_envs([te, ee]))
                elif tv is False:
                    self.process_stmts(stmt.orelse, env, fn_ctx)
                elif tv is True:
                    self.process_stmts(stmt.body, env, fn_ctx)
                else:
                    te, ee = dict(env), dict(env)
                    self.process_stmts(stmt.body, te, fn_ctx)
                    self.process_stmts(stmt.orelse, ee, fn_ctx)
                    env.clear()
                    env.update(merge_envs([te, ee]))
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                iv = self._eval_expr(stmt.iter, env, fn_ctx)
                consume_value(self, iv, env, int(getattr(stmt, "lineno", 1)), fn_ctx)
                be = dict(env)
                if fn_ctx is not None:
                    fn_ctx.local_names.update(bound_target_names(stmt.target))
                bind_target(stmt.target, iv.elem or SAFE, be)
                self.process_stmts(stmt.body, be, fn_ctx)
                non_empty = isinstance(stmt.iter, (ast.List, ast.Tuple, ast.Set)) and bool(
                    stmt.iter.elts
                )
                ee = dict(be) if non_empty else merge_envs([env, be])
                self.process_stmts(stmt.orelse, ee, fn_ctx)
                env.clear()
                env.update(ee if non_empty else merge_envs([be, ee]))
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    cv = self._eval_expr(item.context_expr, env, fn_ctx)
                    if item.optional_vars is not None:
                        if fn_ctx is not None:
                            fn_ctx.local_names.update(bound_target_names(item.optional_vars))
                        bind_target(item.optional_vars, cv.elem or cv, env)
                self.process_stmts(stmt.body, env, fn_ctx)
            elif isinstance(stmt, ast.Try):
                prefixes, be = [dict(env)], dict(env)
                for bs in stmt.body:
                    self.process_stmts([bs], be, fn_ctx)
                    prefixes.append(dict(be))
                ee = dict(be)
                self.process_stmts(stmt.orelse, ee, fn_ctx)
                m_pre, ex_envs = merge_envs(prefixes), [ee]
                for h in stmt.handlers:
                    he = dict(m_pre)
                    if h.name:
                        he[h.name] = Binding("bound", SAFE)
                    self.process_stmts(h.body, he, fn_ctx)
                    ex_envs.append(he)
                m_try = merge_envs(ex_envs)
                self.process_stmts(stmt.finalbody, m_try, fn_ctx)
                env.clear()
                env.update(m_try)
            elif isinstance(stmt, ast.Match):
                self._eval_expr(stmt.subject, env, fn_ctx)
                cenvs, has_wc = [], False
                for case in stmt.cases:
                    ce = dict(env)
                    for nm in pattern_bound_names(case.pattern):
                        if fn_ctx is not None:
                            fn_ctx.local_names.add(nm)
                        ce[nm] = Binding("bound", SAFE)
                    if case.guard is not None:
                        self._eval_expr(case.guard, ce, fn_ctx)
                    self.process_stmts(case.body, ce, fn_ctx)
                    cenvs.append(ce)
                    if isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None:
                        has_wc = True
                if not has_wc:
                    cenvs.append(dict(env))
                env.clear()
                env.update(merge_envs(cenvs))
            elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                for al in stmt.names:
                    if al.name != "*":
                        env[al.asname or al.name.split(".")[0]] = Binding("bound", SAFE)
            else:
                for ch in ast.iter_child_nodes(stmt):
                    if isinstance(ch, ast.expr):
                        self._eval_expr(ch, env, fn_ctx)
