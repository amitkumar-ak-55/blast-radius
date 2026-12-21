"""1-hop intra-repo mount helper expansion for FastAPI routers."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from blastradius.extractors.fastapi_helpers import RouterVarIndex, _resolve_router_ref
from blastradius.extractors.fastapi_prefix import (
    ModuleResolver,
    StrEvalResult,
    _resolve_imported_target,
    _resolve_module_alias,
    eval_py_str_expr,
)
from blastradius.extractors.models import DependsRef, MountHelperDef

if TYPE_CHECKING:
    from blastradius.indexer import FileFacts


def expand_mount_helpers(
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
    module_index: dict[str, str],
    resolve_rel_mod: ModuleResolver,
    resolve_module: Callable[[str, str], str | None] | None,
    env_writes: set[str],
    env_defaults: dict[str, set[str]],
    router_index: RouterVarIndex | None = None,
) -> tuple[
    list[tuple[tuple[str, str], tuple[str, str], str, tuple[DependsRef, ...], str]],
    set[tuple[str, str]],
    list[str],
]:
    """Expand 1-hop intra-repo mount helper calls into FastAPI mount edges."""
    helpers_by_file: dict[str, dict[str, MountHelperDef]] = {
        f: {mh.name: mh for mh in facts.mount_helpers}
        for f, facts in file_facts.items()
        if facts.mount_helpers
    }
    expanded: list[tuple[tuple[str, str], tuple[str, str], str, tuple[DependsRef, ...], str]] = []
    unresolved_children: set[tuple[str, str]] = set()
    warnings: list[str] = []
    if not helpers_by_file:
        return expanded, unresolved_children, warnings

    helper_names = {
        mh_name for defs in helpers_by_file.values() for mh_name in defs
    }
    for caller_file, facts in sorted(file_facts.items()):
        if not facts.mount_helper_calls:
            continue
        caller_aliases = {
            al for imp in facts.imports for _orig, al in imp.names if al
        }
        has_star_imp = any(
            orig == "*" for imp in facts.imports for orig, _ in imp.names
        )
        for mc in facts.mount_helper_calls:
            helper_hit: tuple[str, MountHelperDef] | None = None
            if "." not in mc.callee_expr:
                if (
                    not has_star_imp
                    and mc.callee_expr not in helper_names
                    and mc.callee_expr not in caller_aliases
                ):
                    continue
                local_mh = helpers_by_file.get(caller_file, {}).get(mc.callee_expr)
                if local_mh is not None:
                    helper_hit = (caller_file, local_mh)
                else:
                    imp_tgt = _resolve_imported_target(
                        mc.callee_expr, caller_file, file_facts, import_map,
                        module_index, resolve_rel_mod, resolve_module,
                    )
                    if imp_tgt is not None:
                        mh = helpers_by_file.get(imp_tgt[0], {}).get(imp_tgt[1])
                        if mh is not None:
                            helper_hit = (imp_tgt[0], mh)
            else:
                head, tail = mc.callee_expr.rsplit(".", 1)
                if tail not in helper_names:
                    continue
                tgt_file = _resolve_module_alias(
                    head, caller_file, file_facts, import_map, module_index,
                    resolve_rel_mod, resolve_module,
                )
                if tgt_file is not None:
                    mh = helpers_by_file.get(tgt_file, {}).get(tail)
                    if mh is not None:
                        helper_hit = (tgt_file, mh)
            if helper_hit is None:
                continue
            helper_file, helper = helper_hit
            bound: dict[str, tuple[str, str]] = {}
            bind_ok = len(mc.pos_args) <= helper.pos_count
            if bind_ok:
                for idx, arg_expr in enumerate(mc.pos_args):
                    bound[helper.params[idx]] = (arg_expr, caller_file)
                for kw_name, kw_expr in mc.kw_args:
                    if kw_name in helper.params:
                        if kw_name in bound:
                            bind_ok = False
                            break
                        bound[kw_name] = (kw_expr, caller_file)
            if not bind_ok:
                continue
            for p_name, d_expr in helper.defaults:
                bound.setdefault(p_name, (d_expr, helper_file))
            if helper.child_param not in bound:
                continue
            if helper.parent_is_param and helper.parent_expr not in bound:
                continue
            child_key = _resolve_router_ref(
                bound[helper.child_param][0], caller_file, file_facts, import_map,
                module_index, resolve_rel_mod, resolve_module=resolve_module,
                index=router_index,
            )
            if child_key is None:
                continue
            parent_key = (
                (caller_file, bound[helper.parent_expr][0])
                if helper.parent_is_param
                else (helper_file, helper.parent_expr)
            )
            local_env: dict[str, StrEvalResult] = {}
            for pname, (pexpr, porigin) in bound.items():
                if pname == helper.child_param or (
                    helper.parent_is_param and pname == helper.parent_expr
                ):
                    continue
                ev = eval_py_str_expr(
                    pexpr, porigin, {}, file_facts, import_map, module_index,
                    resolve_rel_mod, resolve_module, env_writes, env_defaults,
                )
                if ev is not None:
                    local_env[pname] = ev
            assumps: tuple[str, ...] = ()
            if helper.prefix_expr == "":
                mount_prefix = ""
            else:
                res_pfx = eval_py_str_expr(
                    helper.prefix_expr, helper_file, local_env, file_facts, import_map,
                    module_index, resolve_rel_mod, resolve_module, env_writes, env_defaults,
                )
                if res_pfx is None:
                    warnings.append(
                        f"unresolved dynamic prefix {helper.prefix_expr!r} in mount helper "
                        f"{helper.name} for router {child_key[1]}"
                    )
                    unresolved_children.add(child_key)
                    continue
                mount_prefix, assumps = res_pfx
            warnings.extend(assumps)
            expanded.append(
                (parent_key, child_key, mount_prefix, helper.dependencies, caller_file)
            )
    return expanded, unresolved_children, warnings
