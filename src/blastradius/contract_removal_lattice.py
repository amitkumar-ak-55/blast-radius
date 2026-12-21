"""Lattice values, bindings, and environment merges for Python removal analysis."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Literal

BindingState = Literal["bound", "maybe_unbound", "deleted", "maybe_deleted"]


@dataclass(frozen=True)
class Val:
    """Abstract value provenance for removed-dependency safety proof."""

    is_dep: bool = False
    has_target: bool = False
    cids: frozenset[str] = frozenset()
    refs: frozenset[str] = frozenset()
    params: frozenset[int] = frozenset()
    elem: Val | None = None
    items: tuple[Val, ...] | None = None


SAFE = Val()
TARGET = Val(has_target=True)
DEP = Val(is_dep=True)


@dataclass
class FnCtx:
    """Mutable collection context while analyzing a single function or lambda body."""

    local_names: set[str]
    called_refs: set[str] = field(default_factory=set)
    called_params: set[int] = field(default_factory=set)
    called_calls: list[tuple[str, tuple[Val, ...], dict[str, Val]]] = field(default_factory=list)
    ret_val: Val = SAFE
    direct_target: bool = False


@dataclass(frozen=True)
class Binding:
    """Module/local variable state + abstract value."""

    state: BindingState
    val: Val = SAFE


def static_const_truthiness(expr: ast.expr) -> bool | None:
    """Return bool for provably constant literal conditions, else None."""
    if isinstance(expr, ast.Constant):
        if isinstance(expr.value, (bool, int, float, str, bytes, type(None))):
            return bool(expr.value)
        return None
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        inner = static_const_truthiness(expr.operand)
        return None if inner is None else (not inner)
    return None


def val_is_safe(v: Val) -> bool:
    """Return True only when ``v`` cannot reach the removed/replacement target."""
    if v.is_dep or v.has_target or v.cids or v.refs or v.params:
        return False
    if v.elem is not None and not val_is_safe(v.elem):
        return False
    if v.items is not None and any(not val_is_safe(it) for it in v.items):
        return False
    return True


def join_val(a: Val, b: Val, *, depth: int = 0) -> Val:
    """Join two abstract values without losing taint or callable provenance."""
    if a == b:
        return a
    if depth >= 2:
        if val_is_safe(a) and val_is_safe(b):
            return SAFE
        return DEP
    elem: Val | None = None
    if a.elem is not None and b.elem is not None:
        elem = join_val(a.elem, b.elem, depth=depth + 1)
    elif a.elem is not None:
        elem = a.elem
    elif b.elem is not None:
        elem = b.elem
    return Val(
        is_dep=a.is_dep or b.is_dep,
        has_target=a.has_target or b.has_target,
        cids=a.cids | b.cids,
        refs=a.refs | b.refs,
        params=a.params | b.params,
        elem=elem,
        items=a.items if a.items == b.items else None,
    )


def merge_envs(envs: list[dict[str, Binding]]) -> dict[str, Binding]:
    """Conservatively merge control-flow branch environments."""
    if not envs:
        return {}
    if len(envs) == 1:
        return dict(envs[0])
    keys: set[str] = set()
    for e in envs:
        keys.update(e)
    out: dict[str, Binding] = {}
    for k in keys:
        states: set[str] = set()
        val: Val | None = None
        for e in envs:
            b = e.get(k)
            if b is None:
                states.add("unbound")
            else:
                states.add(b.state)
                val = b.val if val is None else join_val(val, b.val)
        mval = val or SAFE
        if states == {"deleted"}:
            out[k] = Binding("deleted", SAFE)
        elif "deleted" in states or "maybe_deleted" in states:
            out[k] = Binding("maybe_deleted", mval)
        elif "unbound" in states or "maybe_unbound" in states:
            out[k] = Binding("maybe_unbound", mval)
        else:
            out[k] = Binding("bound", mval)
    return out


def bind_target(tgt: ast.AST, val: Val, env: dict[str, Binding]) -> None:
    """Bind assignment/loop/with/match target(s) into ``env``."""
    if isinstance(tgt, ast.Name):
        env[tgt.id] = Binding("bound", val)
        return
    if isinstance(tgt, (ast.Tuple, ast.List)):
        elts = tgt.elts
        star_idxs = [i for i, e in enumerate(elts) if isinstance(e, ast.Starred)]
        if val.items is not None and not star_idxs and len(elts) == len(val.items):
            for sub, iv in zip(elts, val.items, strict=True):
                bind_target(sub, iv, env)
            return
        if val.items is not None and len(star_idxs) == 1 and len(val.items) >= len(elts) - 1:
            si = star_idxs[0]
            after = len(elts) - si - 1
            for i in range(si):
                bind_target(elts[i], val.items[i], env)
            end_slice = len(val.items) - after if after else len(val.items)
            mid_items = val.items[si:end_slice]
            mid_elem = SAFE
            for mv in mid_items:
                mid_elem = join_val(mid_elem, mv)
            star_node = elts[si]
            if isinstance(star_node, ast.Starred):
                bind_target(star_node.value, Val(elem=mid_elem, items=mid_items), env)
            for j in range(after):
                bind_target(elts[si + 1 + j], val.items[end_slice + j], env)
            return
        fallback = val.elem if val.elem is not None else (
            Val(is_dep=not val_is_safe(val)) if not val_is_safe(val) else SAFE
        )
        for sub in elts:
            if isinstance(sub, ast.Starred):
                bind_target(sub.value, Val(elem=fallback), env)
            else:
                bind_target(sub, fallback, env)
        return
    if isinstance(tgt, ast.Starred):
        bind_target(tgt.value, val, env)


def pattern_bound_names(pattern: ast.AST) -> set[str]:
    """Return all variable names bound by a structural ``match`` pattern."""
    if isinstance(pattern, ast.MatchAs):
        out = pattern_bound_names(pattern.pattern) if pattern.pattern else set()
        if pattern.name:
            out.add(pattern.name)
        return out
    if isinstance(pattern, ast.MatchStar):
        return {pattern.name} if pattern.name else set()
    if isinstance(pattern, ast.MatchSequence):
        seq_out: set[str] = set()
        for p in pattern.patterns:
            seq_out.update(pattern_bound_names(p))
        return seq_out
    if isinstance(pattern, ast.MatchMapping):
        map_out = {pattern.rest} if pattern.rest else set()
        for p in pattern.patterns:
            map_out.update(pattern_bound_names(p))
        return map_out
    if isinstance(pattern, ast.MatchClass):
        cls_out: set[str] = set()
        for p in (*pattern.patterns, *pattern.kwd_patterns):
            cls_out.update(pattern_bound_names(p))
        return cls_out
    if isinstance(pattern, ast.MatchOr):
        or_out: set[str] = set()
        for p in pattern.patterns:
            or_out.update(pattern_bound_names(p))
        return or_out
    return set()


def index_module_unsafe_bindings(
    tree: ast.Module,
) -> tuple[bool, dict[str, int], dict[str, str]]:
    """Pre-index star/multiple imports and first top-level shadows/rebinds once per AST."""
    from blastradius.contract_checks import _target_names

    has_star = False
    imp_counts: dict[str, int] = {}
    first: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
                has_star = True
            for a in node.names:
                nm = a.asname or a.name.split(".")[0]
                imp_counts[nm] = imp_counts.get(nm, 0) + 1
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            first.setdefault(stmt.name, "shadowed_by_definition")
        elif isinstance(stmt, (ast.Assign, ast.AugAssign)):
            for t in stmt.targets if isinstance(stmt, ast.Assign) else (stmt.target,):
                for nm in _target_names(t):
                    first.setdefault(nm, "rebound_name")
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            for nm in _target_names(stmt.target):
                first.setdefault(nm, "rebound_name")
        elif isinstance(stmt, (ast.If, ast.Try, ast.With)):
            for sub in ast.walk(stmt):
                if isinstance(sub, (ast.Import, ast.ImportFrom)):
                    for a in sub.names:
                        first.setdefault(a.asname or a.name.split(".")[0], "conditional_import")
                elif isinstance(sub, ast.Assign):
                    for t in sub.targets:
                        for nm in _target_names(t):
                            first.setdefault(nm, "rebound_name")
                elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    first.setdefault(sub.name, "shadowed_by_definition")
    return has_star, imp_counts, first


def lookup_unsafe_binding(
    indexed: tuple[bool, dict[str, int], dict[str, str]], local_name: str
) -> str | None:
    """Return module-level / import ambiguity reason for ``local_name``."""
    return (
        "star_import"
        if indexed[0]
        else "multiple_imports"
        if indexed[1].get(local_name, 0) > 1
        else indexed[2].get(local_name)
    )
