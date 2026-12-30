"""Sequential Python outgoing alias flow, producer surface, and dead-branch helpers."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from typing import Any

from blastradius.contract_removal_lattice import static_const_truthiness

# Binding kinds: ("sym", prod_file, orig) | ("mod", prod_file, "") | ("local"|"ambig"|"del", ...)
OutBinding = tuple[str, str, str]


def inspect_py_producer_surface(
    prod_src: str,
    prod_file: str = "",
    mod_to_file: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, str], set[str], bool]:
    """Return ``(sigs, inelig, known_non_sig_names, is_dynamic_or_unparseable)``."""
    from blastradius.contract_checks import _extract_py_sigs, _target_names

    sigs, inelig = _extract_py_sigs(prod_src)
    if not prod_src:
        return sigs, inelig, set(), False
    try:
        tree = ast.parse(prod_src)
    except SyntaxError:
        return sigs, inelig, set(), True

    non_sig: set[str] = set()
    is_dyn = False

    def _collect_stmt_binds(stmts: list[ast.stmt], *, top_level: bool) -> None:
        nonlocal is_dyn
        for s in stmts:
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if s.name == "__getattr__" and top_level:
                    is_dyn = True
                if not top_level:
                    non_sig.add(s.name)
            elif isinstance(s, ast.ClassDef):
                non_sig.add(s.name)
            elif isinstance(s, ast.Assign):
                for t in s.targets:
                    non_sig.update(_target_names(t))
            elif isinstance(s, ast.AnnAssign):
                non_sig.update(_target_names(s.target))
            elif isinstance(s, ast.AugAssign):
                non_sig.update(_target_names(s.target))
            elif isinstance(s, (ast.Import, ast.ImportFrom)):
                if isinstance(s, ast.ImportFrom) and any(a.name == "*" for a in s.names):
                    is_dyn = True
                for a in s.names:
                    if a.name != "*":
                        non_sig.add(a.asname or a.name.split(".")[0])
            elif isinstance(s, ast.If):
                tv = static_const_truthiness(s.test)
                if tv is not False:
                    _collect_stmt_binds(s.body, top_level=False)
                if tv is not True:
                    _collect_stmt_binds(s.orelse, top_level=False)
            elif isinstance(
                s, (ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, ast.Try, ast.Match)
            ):
                for ch in ast.iter_child_nodes(s):
                    if isinstance(ch, ast.stmt):
                        _collect_stmt_binds([ch], top_level=False)
                    elif hasattr(ch, "body"):
                        _collect_stmt_binds(getattr(ch, "body", []), top_level=False)

    _collect_stmt_binds(tree.body, top_level=True)
    if prod_file.endswith("/__init__.py") and mod_to_file:
        pkg = prod_file[: -len("/__init__.py")].replace("/", ".")
        prefix = f"{pkg}."
        for mp in mod_to_file:
            if mp.startswith(prefix):
                sub = mp[len(prefix) :].split(".", 1)[0]
                if sub:
                    non_sig.add(sub)
    return sigs, inelig, non_sig, is_dyn


def _merge_out_envs(envs: list[dict[str, OutBinding]]) -> dict[str, OutBinding]:
    if len(envs) == 1:
        return dict(envs[0])
    keys: set[str] = set()
    for e in envs:
        keys.update(e)
    out: dict[str, OutBinding] = {}
    for k in keys:
        vals = [e.get(k, ("local", "", "")) for e in envs]
        first = vals[0]
        if all(v == first for v in vals):
            out[k] = first
        elif any(v[0] in ("sym", "mod", "ambig") for v in vals):
            rsn = next((v[1] for v in vals if v[0] == "ambig"), "conditional_rebind")
            out[k] = ("ambig", rsn, "")
        else:
            out[k] = ("local", "", "")
    return out


def _eval_rhs_binding(expr: ast.expr, env: dict[str, OutBinding]) -> OutBinding:
    from blastradius.contract_outgoing_extra import dotted_attr_chain

    if isinstance(expr, ast.Name):
        return env.get(expr.id, ("local", "", ""))
    if isinstance(expr, ast.Attribute):
        chain = dotted_attr_chain(expr)
        if chain is not None and len(chain) >= 2:
            for split in range(len(chain) - 1, 0, -1):
                prefix = ".".join(chain[:split])
                if (
                    (b := env.get(prefix)) is not None
                    and b[0] == "mod"
                    and split == len(chain) - 1
                ):
                    return ("sym", b[1], chain[-1])
    return ("local", "", "")


def _visit_expr_calls(
    node: ast.AST,
    env: dict[str, OutBinding],
    enclosing: str,
    out: list[tuple[ast.Call, str, str, str, str]],
) -> None:
    from blastradius.contract_outgoing_extra import dotted_attr_chain

    if isinstance(node, ast.Call):
        fn = node.func
        if isinstance(fn, ast.Name):
            b = env.get(fn.id)
            if b is not None:
                if b[0] == "sym":
                    out.append((node, enclosing, "sym", b[1], b[2]))
                elif b[0] == "ambig":
                    out.append((node, enclosing, "ambig", "", b[1]))
                elif b[0] == "del":
                    out.append((node, enclosing, "del", "", "deleted_binding"))
        elif isinstance(fn, ast.Attribute):
            chain = dotted_attr_chain(fn)
            if chain is not None and len(chain) >= 2:
                prefix = ".".join(chain[:-1])
                b = env.get(prefix)
                if b is not None:
                    if b[0] == "mod":
                        out.append((node, enclosing, "sym", b[1], chain[-1]))
                    elif b[0] == "sym":
                        out.append((node, enclosing, "sym", b[1], f"{b[2]}.{chain[-1]}"))
                    elif b[0] == "ambig":
                        out.append((node, enclosing, "ambig", "", b[1]))
                    elif b[0] == "del":
                        out.append((node, enclosing, "del", "", "deleted_binding"))
                elif len(chain) >= 3:
                    mod_prefix = ".".join(chain[:-2])
                    mb = env.get(mod_prefix)
                    if mb is not None and mb[0] == "mod":
                        out.append((node, enclosing, "sym", mb[1], f"{chain[-2]}.{chain[-1]}"))
        else:
            _visit_expr_calls(fn, env, enclosing, out)
        for a in node.args:
            _visit_expr_calls(a, env, enclosing, out)
        for kw in node.keywords:
            _visit_expr_calls(kw.value, env, enclosing, out)
        return
    if isinstance(node, ast.Lambda):
        for de in (*node.args.defaults, *(x for x in node.args.kw_defaults if x is not None)):
            _visit_expr_calls(de, env, enclosing, out)
        lam_env = dict(env)
        for pa in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            lam_env[pa.arg] = ("local", "", "")
        if node.args.vararg:
            lam_env[node.args.vararg.arg] = ("local", "", "")
        if node.args.kwarg:
            lam_env[node.args.kwarg.arg] = ("local", "", "")
        _visit_expr_calls(node.body, lam_env, enclosing, out)
        return
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        from blastradius.contract_checks import _target_names

        c_env = dict(env)
        for gen in node.generators:
            _visit_expr_calls(gen.iter, c_env, enclosing, out)
            for nm in _target_names(gen.target):
                c_env[nm] = ("local", "", "")
            for ifn in gen.ifs:
                _visit_expr_calls(ifn, c_env, enclosing, out)
        for ch in ast.iter_child_nodes(node):
            if ch not in node.generators:
                _visit_expr_calls(ch, c_env, enclosing, out)
        return
    for ch in ast.iter_child_nodes(node):
        _visit_expr_calls(ch, env, enclosing, out)


def _walk_stmt_list(
    stmts: list[ast.stmt],
    env: dict[str, OutBinding],
    enclosing: str,
    out: list[tuple[ast.Call, str, str, str, str]],
    local_defs: Mapping[str, str] | None = None,
) -> None:
    from blastradius.contract_checks import _target_names

    for s in stmts:
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in s.decorator_list:
                _visit_expr_calls(dec, env, enclosing, out)
            for de in (*s.args.defaults, *(x for x in s.args.kw_defaults if x is not None)):
                _visit_expr_calls(de, env, enclosing, out)
            if enclosing:
                env[s.name] = ("local", "", "")
            elif local_defs and s.name in local_defs:
                env[s.name] = ("sym", local_defs[s.name], s.name)
            elif s.name in env and env[s.name][0] == "sym":
                # Top-level ``def f`` shadows imported symbol unless local to this file.
                env[s.name] = ("ambig", "shadowed_by_definition", "")
            fn_env = dict(env)
            for pa in (*s.args.posonlyargs, *s.args.args, *s.args.kwonlyargs):
                fn_env[pa.arg] = ("local", "", "")
            if s.args.vararg:
                fn_env[s.args.vararg.arg] = ("local", "", "")
            if s.args.kwarg:
                fn_env[s.args.kwarg.arg] = ("local", "", "")
            next_enc = f"{enclosing}.{s.name}" if enclosing else s.name
            _walk_stmt_list(s.body, fn_env, next_enc, out, local_defs)
        elif isinstance(s, ast.ClassDef):
            for dec in s.decorator_list:
                _visit_expr_calls(dec, env, enclosing, out)
            for b in (*s.bases, *(kw.value for kw in s.keywords)):
                _visit_expr_calls(b, env, enclosing, out)
            if not enclosing and local_defs and s.name in local_defs:
                env[s.name] = ("sym", local_defs[s.name], s.name)
            else:
                env[s.name] = ("local", "", "")
            next_enc = f"{enclosing}.{s.name}" if enclosing else s.name
            _walk_stmt_list(s.body, dict(env), next_enc, out, local_defs)
        elif isinstance(s, ast.Assign):
            _visit_expr_calls(s.value, env, enclosing, out)
            rhs = _eval_rhs_binding(s.value, env)
            for tgt in s.targets:
                for sub in ast.iter_child_nodes(tgt):
                    _visit_expr_calls(sub, env, enclosing, out)
                if isinstance(tgt, ast.Name):
                    env[tgt.id] = rhs
                else:
                    for nm in _target_names(tgt):
                        env[nm] = ("local", "", "")
        elif isinstance(s, ast.AnnAssign):
            if s.value is not None:
                _visit_expr_calls(s.value, env, enclosing, out)
                rhs = _eval_rhs_binding(s.value, env)
                if isinstance(s.target, ast.Name):
                    env[s.target.id] = rhs
                else:
                    for nm in _target_names(s.target):
                        env[nm] = ("local", "", "")
        elif isinstance(s, ast.AugAssign):
            _visit_expr_calls(s.value, env, enclosing, out)
            for nm in _target_names(s.target):
                env[nm] = ("local", "", "")
        elif isinstance(s, ast.Delete):
            for tgt in s.targets:
                for nm in _target_names(tgt):
                    env[nm] = ("del", "", "")
        elif isinstance(s, ast.If):
            _visit_expr_calls(s.test, env, enclosing, out)
            tv = static_const_truthiness(s.test)
            if tv is True:
                _walk_stmt_list(s.body, env, enclosing, out, local_defs)
            elif tv is False:
                _walk_stmt_list(s.orelse, env, enclosing, out, local_defs)
            else:
                te, ee = dict(env), dict(env)
                _walk_stmt_list(s.body, te, enclosing, out, local_defs)
                _walk_stmt_list(s.orelse, ee, enclosing, out, local_defs)
                env.clear()
                env.update(_merge_out_envs([te, ee]))
        elif isinstance(s, ast.While):
            _visit_expr_calls(s.test, env, enclosing, out)
            tv = static_const_truthiness(s.test)
            if tv is False:
                _walk_stmt_list(s.orelse, env, enclosing, out, local_defs)
            else:
                be, ee = dict(env), dict(env)
                _walk_stmt_list(s.body, be, enclosing, out, local_defs)
                _walk_stmt_list(s.orelse, ee, enclosing, out, local_defs)
                env.clear()
                env.update(_merge_out_envs([be, ee]))
        elif isinstance(s, (ast.For, ast.AsyncFor)):
            _visit_expr_calls(s.iter, env, enclosing, out)
            be = dict(env)
            for nm in _target_names(s.target):
                be[nm] = ("local", "", "")
            _walk_stmt_list(s.body, be, enclosing, out, local_defs)
            ee = _merge_out_envs([env, be])
            _walk_stmt_list(s.orelse, ee, enclosing, out, local_defs)
            env.clear()
            env.update(_merge_out_envs([be, ee]))
        elif isinstance(s, (ast.With, ast.AsyncWith)):
            for item in s.items:
                _visit_expr_calls(item.context_expr, env, enclosing, out)
                if item.optional_vars is not None:
                    for nm in _target_names(item.optional_vars):
                        env[nm] = ("local", "", "")
            _walk_stmt_list(s.body, env, enclosing, out, local_defs)
        elif isinstance(s, ast.Try):
            prefixes, be = [dict(env)], dict(env)
            for bs in s.body:
                _walk_stmt_list([bs], be, enclosing, out, local_defs)
                prefixes.append(dict(be))
            ee = dict(be)
            _walk_stmt_list(s.orelse, ee, enclosing, out, local_defs)
            m_pre, ex_envs = _merge_out_envs(prefixes), [ee]
            for h in s.handlers:
                he = dict(m_pre)
                if h.name:
                    he[h.name] = ("local", "", "")
                _walk_stmt_list(h.body, he, enclosing, out, local_defs)
                ex_envs.append(he)
            m_try = _merge_out_envs(ex_envs)
            _walk_stmt_list(s.finalbody, m_try, enclosing, out, local_defs)
            env.clear()
            env.update(m_try)
        elif isinstance(s, (ast.Import, ast.ImportFrom)):
            continue
        else:
            _visit_expr_calls(s, env, enclosing, out)


def collect_py_outgoing_calls(
    tree: ast.Module,
    direct_syms: Mapping[str, tuple[str, str]],
    mod_aliases: Mapping[str, str],
    local_defs: Mapping[str, str] | None = None,
) -> list[tuple[ast.Call, str, str, str, str]]:
    """Collect sequential outgoing Python calls resolving assignment aliases cleanly."""
    env: dict[str, OutBinding] = {}
    for loc, (pf, orig) in direct_syms.items():
        env[loc] = ("sym", pf, orig)
    if local_defs:
        for fn_nm, cur_file in local_defs.items():
            if fn_nm not in env:
                env[fn_nm] = ("sym", cur_file, fn_nm)
    for mod_chain, pf in mod_aliases.items():
        env[mod_chain] = ("mod", pf, "")
    out: list[tuple[ast.Call, str, str, str, str]] = []
    _walk_stmt_list(tree.body, env, "", out, local_defs)
    return out
