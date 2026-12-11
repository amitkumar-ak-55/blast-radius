"""Bounded static prefix constant and 1-hop mount helper resolution for FastAPI."""

from __future__ import annotations

import ast
from collections.abc import Callable
from typing import TYPE_CHECKING

from blastradius.extractors.fastapi_helpers import _expr_name

if TYPE_CHECKING:
    from blastradius.indexer import FileFacts

ModuleResolver = Callable[[str, str], str | None]
StrEvalResult = tuple[str, tuple[str, ...]]
_MAX_EVAL_DEPTH = 8


def _parse_expr(expr_src: str) -> ast.expr | None:
    try:
        node = ast.parse(expr_src, mode="eval")
        return node.body
    except SyntaxError:
        return None


def _env_call_info(call: ast.Call) -> tuple[str, ast.expr | None] | None:
    """Return ``(env_key, default_expr_or_none)`` for ``os.getenv`` / ``os.environ.get``."""
    callee = _expr_name(call.func)
    if callee not in ("os.getenv", "os.environ.get", "getenv"):
        return None
    key_node: ast.expr | None = call.args[0] if call.args else None
    if key_node is None:
        for kw in call.keywords:
            if kw.arg == "key":
                key_node = kw.value
                break
    if not isinstance(key_node, ast.Constant) or not isinstance(key_node.value, str):
        return None
    env_key = key_node.value.strip()
    if not env_key:
        return None
    default_node: ast.expr | None = call.args[1] if len(call.args) > 1 else None
    if default_node is None:
        for kw in call.keywords:
            if kw.arg == "default":
                default_node = kw.value
                break
    return env_key, default_node


def collect_env_context(
    file_facts: dict[str, FileFacts],
) -> tuple[set[str], dict[str, set[str]]]:
    """Collect mutated env keys and observed static defaults for conflict detection."""
    env_writes: set[str] = set()
    env_defaults: dict[str, set[str]] = {}
    for facts in file_facts.values():
        for ref in facts.env_refs:
            if ref.access_kind == "write":
                env_writes.add(ref.key)
        for assign in facts.assignments:
            expr = _parse_expr(assign.value_source)
            if expr is None:
                continue
            if (
                isinstance(expr, ast.BoolOp)
                and isinstance(expr.op, ast.Or)
                and len(expr.values) == 2
            ):
                lhs, rhs = expr.values
                if (
                    isinstance(lhs, ast.Call)
                    and (info := _env_call_info(lhs)) is not None
                    and isinstance(rhs, ast.Constant)
                    and isinstance(rhs.value, str)
                ):
                    env_defaults.setdefault(info[0], set()).add(rhs.value.strip())
            elif isinstance(expr, ast.Call) and (info := _env_call_info(expr)) is not None:
                if isinstance(info[1], ast.Constant) and isinstance(info[1].value, str):
                    env_defaults.setdefault(info[0], set()).add(info[1].value.strip())
    return env_writes, env_defaults


def _resolve_imported_target(
    ident: str,
    from_file: str,
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
    module_index: dict[str, str],
    resolve_rel_mod: ModuleResolver,
    resolve_module: Callable[[str, str], str | None] | None,
) -> tuple[str, str] | None:
    fmap = import_map.get(from_file, {})
    if ident in fmap:
        tgt_qn, tgt_file = fmap[ident]
        return tgt_file, tgt_qn.rsplit(".", 1)[-1]
    facts = file_facts.get(from_file)
    if facts is None:
        return None

    def _lookup_mod(mod_name: str) -> str | None:
        if resolve_module is not None:
            hit = resolve_module(from_file, mod_name)
            if hit is not None:
                return hit
        return module_index.get(mod_name)

    for imp in facts.imports:
        if not imp.is_from:
            continue
        res_mod = resolve_rel_mod(from_file, imp.module)
        tgt_file_opt = _lookup_mod(res_mod) if res_mod else None
        if tgt_file_opt is None:
            continue
        for orig, alias in imp.names:
            if (alias or orig) == ident:
                return tgt_file_opt, orig
    return None


def _resolve_module_alias(
    mod_alias: str,
    from_file: str,
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
    module_index: dict[str, str],
    resolve_rel_mod: ModuleResolver,
    resolve_module: Callable[[str, str], str | None] | None,
) -> str | None:
    fmap = import_map.get(from_file, {})
    if mod_alias in fmap:
        return fmap[mod_alias][1]
    facts = file_facts.get(from_file)
    if facts is None:
        return None

    def _lookup_mod(mod_name: str) -> str | None:
        if resolve_module is not None:
            hit = resolve_module(from_file, mod_name)
            if hit is not None:
                return hit
        return module_index.get(mod_name)

    if (direct := _lookup_mod(mod_alias)) is not None:
        return direct
    for imp in facts.imports:
        if not imp.is_from:
            for orig, alias in imp.names:
                if (alias or orig.split(".", 1)[0]) == mod_alias:
                    if (hit := _lookup_mod(orig)) is not None:
                        return hit
            continue
        res_mod = resolve_rel_mod(from_file, imp.module)
        for orig, alias in imp.names:
            if (alias or orig) == mod_alias:
                sub_mod = f"{res_mod}.{orig}" if res_mod else orig
                if (hit := _lookup_mod(sub_mod)) is not None:
                    return hit
    return None


def _eval_ast_str(
    node: ast.expr,
    from_file: str,
    local_env: dict[str, StrEvalResult],
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
    module_index: dict[str, str],
    resolve_rel_mod: ModuleResolver,
    resolve_module: Callable[[str, str], str | None] | None,
    env_writes: set[str],
    env_defaults: dict[str, set[str]],
    visited: frozenset[tuple[str, str]],
    depth: int,
) -> StrEvalResult | None:
    if depth > _MAX_EVAL_DEPTH:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.strip(), ()
    if isinstance(node, ast.Name):
        ident = node.id
        if ident in local_env:
            return local_env[ident]
        key = (from_file, ident)
        if key in visited:
            return None
        facts = file_facts.get(from_file)
        if facts is not None:
            matches = [a.value_source for a in facts.assignments if a.name == ident]
            if matches:
                resolved_vals: list[StrEvalResult] = []
                for val_src in matches:
                    parsed = _parse_expr(val_src)
                    if parsed is None:
                        return None
                    ev = _eval_ast_str(
                        parsed, from_file, {}, file_facts, import_map, module_index,
                        resolve_rel_mod, resolve_module, env_writes, env_defaults,
                        visited | {key}, depth + 1,
                    )
                    if ev is None:
                        return None
                    resolved_vals.append(ev)
                first = resolved_vals[0]
                return first if all(v[0] == first[0] for v in resolved_vals) else None
        imp_tgt = _resolve_imported_target(
            ident, from_file, file_facts, import_map, module_index, resolve_rel_mod, resolve_module
        )
        if imp_tgt is not None:
            tgt_file, orig_name = imp_tgt
            return _eval_ast_str(
                ast.Name(id=orig_name), tgt_file, {}, file_facts, import_map, module_index,
                resolve_rel_mod, resolve_module, env_writes, env_defaults,
                visited | {key}, depth + 1,
            )
        return None
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        mod_file = _resolve_module_alias(
            node.value.id, from_file, file_facts, import_map, module_index,
            resolve_rel_mod, resolve_module,
        )
        if mod_file is None:
            return None
        return _eval_ast_str(
            ast.Name(id=node.attr), mod_file, {}, file_facts, import_map, module_index,
            resolve_rel_mod, resolve_module, env_writes, env_defaults, visited, depth + 1,
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_ast_str(
            node.left, from_file, local_env, file_facts, import_map, module_index,
            resolve_rel_mod, resolve_module, env_writes, env_defaults, visited, depth + 1,
        )
        right = _eval_ast_str(
            node.right, from_file, local_env, file_facts, import_map, module_index,
            resolve_rel_mod, resolve_module, env_writes, env_defaults, visited, depth + 1,
        )
        if left is None or right is None:
            return None
        return left[0] + right[0], tuple(dict.fromkeys((*left[1], *right[1])))
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        assumps: list[str] = []
        for val in node.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                parts.append(val.value)
            elif isinstance(val, ast.FormattedValue) and val.format_spec is None:
                ev = _eval_ast_str(
                    val.value, from_file, local_env, file_facts, import_map, module_index,
                    resolve_rel_mod, resolve_module, env_writes, env_defaults, visited, depth + 1,
                )
                if ev is None:
                    return None
                parts.append(ev[0])
                assumps.extend(ev[1])
            else:
                return None
        return "".join(parts).strip(), tuple(dict.fromkeys(assumps))
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or) and len(node.values) == 2:
        lhs, rhs = node.values
        if isinstance(lhs, ast.Call) and (info := _env_call_info(lhs)) is not None:
            env_key, _ = info
            rhs_ev = _eval_ast_str(
                rhs, from_file, local_env, file_facts, import_map, module_index,
                resolve_rel_mod, resolve_module, env_writes, env_defaults, visited, depth + 1,
            )
            if rhs_ev is None or env_key in env_writes or len(env_defaults.get(env_key, ())) > 1:
                return None
            note = f"assumed static default {rhs_ev[0]!r} for env var {env_key}"
            return rhs_ev[0], tuple(dict.fromkeys((*rhs_ev[1], note)))
    if isinstance(node, ast.Call) and (info := _env_call_info(node)) is not None:
        env_key, def_node = info
        if def_node is None or env_key in env_writes or len(env_defaults.get(env_key, ())) > 1:
            return None
        def_ev = _eval_ast_str(
            def_node, from_file, local_env, file_facts, import_map, module_index,
            resolve_rel_mod, resolve_module, env_writes, env_defaults, visited, depth + 1,
        )
        if def_ev is None:
            return None
        note = f"assumed static default {def_ev[0]!r} for env var {env_key}"
        return def_ev[0], tuple(dict.fromkeys((*def_ev[1], note)))
    return None


def eval_py_str_expr(
    expr_src: str,
    from_file: str,
    local_env: dict[str, StrEvalResult],
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
    module_index: dict[str, str],
    resolve_rel_mod: ModuleResolver,
    resolve_module: Callable[[str, str], str | None] | None,
    env_writes: set[str],
    env_defaults: dict[str, set[str]],
) -> StrEvalResult | None:
    """Evaluate a Python expression source string into a static string + env assumptions."""
    parsed = _parse_expr(expr_src)
    if parsed is None:
        return None
    return _eval_ast_str(
        parsed, from_file, local_env, file_facts, import_map, module_index,
        resolve_rel_mod, resolve_module, env_writes, env_defaults, frozenset(), 0,
    )


def resolve_prefix_str(
    raw_prefix: str,
    from_file: str,
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
    module_index: dict[str, str],
    resolve_rel_mod: ModuleResolver,
    resolve_module: Callable[[str, str], str | None] | None,
    env_writes: set[str],
    env_defaults: dict[str, set[str]],
) -> StrEvalResult | None:
    """Resolve either a literal prefix or an ``$expr:<ast>`` symbolic prefix."""
    if not raw_prefix.startswith("$expr:"):
        return raw_prefix, ()
    return eval_py_str_expr(
        raw_prefix[6:], from_file, {}, file_facts, import_map, module_index,
        resolve_rel_mod, resolve_module, env_writes, env_defaults,
    )
