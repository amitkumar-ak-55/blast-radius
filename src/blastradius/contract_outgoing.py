"""Outgoing Python call and mutated HTTP endpoint diff checkers."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from blastradius.contract_outgoing_extra import collect_client_endpoints
from blastradius.contract_outgoing_extra import lookup_http_candidates
from blastradius.service_ownership import (
    FrontendCall,
    OwnershipIndex,
    changed_frontend_cfg_dirs,
    corroborated_service_for_request,
    is_client_file_in_scope,
    match_http_service_ownership,
)

if TYPE_CHECKING:
    from blastradius.contract_checks import ContractFinding
    from blastradius.indexer import ContractEndpoint

__all__ = [
    "changed_frontend_cfg_dirs",
    "check_python_outgoing_contracts",
    "collect_client_endpoints",
    "compute_disappeared_owned_by_symbol",
    "is_client_file_in_scope",
]


def _norm_ep_path(path: str, param_seg_re: Any) -> str:
    return str(param_seg_re.sub("{}", path.split("?", 1)[0].rstrip("/") or "/"))


def compute_disappeared_owned_by_symbol(
    baseline_client_endpoints: tuple[ContractEndpoint, ...] | None,
    current_client_endpoints: tuple[ContractEndpoint, ...],
    base_by_key: dict[tuple[str, str], list[ContractEndpoint]],
    base_by_path: dict[str, list[ContractEndpoint]],
    base_own: OwnershipIndex,
    changed_files: set[str] | None,
    param_seg_re: Any,
) -> tuple[
    dict[tuple[str, str], int],
    dict[tuple[str, str], Counter[tuple[str, str]]],
    dict[tuple[str, str], Counter[tuple[str, str]]],
]:
    """Match baseline vs current HTTP occurrences per ``(file, symbol)`` multiset."""
    if baseline_client_endpoints is None:
        return {}, {}, {}
    cfg_dirs = changed_frontend_cfg_dirs(changed_files)
    base_by_fs: dict[tuple[str, str], list[ContractEndpoint]] = {}
    base_counts: dict[tuple[str, str], Counter[tuple[str, str]]] = {}
    for b in baseline_client_endpoints:
        if b.protocol != "http":
            continue
        if not is_client_file_in_scope(b.file, changed_files, cfg_dirs):
            continue
        fs = (b.file, b.symbol)
        base_by_fs.setdefault(fs, []).append(b)
        b_key = (b.method.upper(), _norm_ep_path(b.path, param_seg_re))
        base_counts.setdefault(fs, Counter())[b_key] += 1

    curr_counts: dict[tuple[str, str], Counter[tuple[str, str]]] = {}
    for ep in current_client_endpoints:
        if ep.protocol != "http":
            continue
        if not is_client_file_in_scope(ep.file, changed_files, cfg_dirs):
            continue
        fs = (ep.file, ep.symbol)
        curr_counts.setdefault(fs, Counter())[
            (ep.method.upper(), _norm_ep_path(ep.path, param_seg_re))
        ] += 1

    disappeared_owned: dict[tuple[str, str], int] = {}
    for fs, b_list in base_by_fs.items():
        rem_curr = Counter(curr_counts.get(fs, Counter()))
        unmatched_base: list[ContractEndpoint] = []
        # Exact (method, norm_path) matching first, then ANY fallback on same norm_path.
        pass2: list[ContractEndpoint] = []
        for b_ep in b_list:
            b_meth = b_ep.method.upper()
            b_norm = _norm_ep_path(b_ep.path, param_seg_re)
            if rem_curr[(b_meth, b_norm)] > 0:
                rem_curr[(b_meth, b_norm)] -= 1
            else:
                pass2.append(b_ep)
        for b_ep in pass2:
            b_meth = b_ep.method.upper()
            b_norm = _norm_ep_path(b_ep.path, param_seg_re)
            matched_any = False
            if b_meth == "ANY":
                for (cm, cn), cnt in list(rem_curr.items()):
                    if cn == b_norm and cnt > 0:
                        rem_curr[(cm, cn)] -= 1
                        matched_any = True
                        break
            elif rem_curr[("ANY", b_norm)] > 0:
                rem_curr[("ANY", b_norm)] -= 1
                matched_any = True
            if not matched_any:
                unmatched_base.append(b_ep)

        owned_cnt = 0
        froot = base_own.frontend_root_of_file.get(fs[0])
        for b_ep in unmatched_base:
            if not b_ep.path.startswith("/") or "*" in b_ep.path:
                continue
            b_meth = b_ep.method.upper()
            b_norm = _norm_ep_path(b_ep.path, param_seg_re)
            bcands = lookup_http_candidates(b_norm, b_meth, base_by_key, base_by_path)
            b_evid = corroborated_service_for_request(froot, b_ep.path, base_own)
            b_dec = match_http_service_ownership(
                FrontendCall(b_ep.path, b_meth, froot, b_evid), tuple(bcands), base_own
            )
            if b_dec.status == "owned":
                owned_cnt += 1
        if owned_cnt > 0:
            disappeared_owned[fs] = owned_cnt
    return disappeared_owned, base_counts, curr_counts


def check_python_outgoing_contracts(
    edited_file: str,
    old_src: str,
    new_src: str,
    producer_sources: dict[str, str],
    old_aliases: dict[str, dict[str, tuple[str, str]]],
    new_aliases: dict[str, dict[str, tuple[str, str]]],
    *,
    old_module_aliases: dict[str, dict[str, str]] | None = None,
    new_module_aliases: dict[str, dict[str, str]] | None = None,
    same_file_check: bool = False,
    suppress_same_file_compat: bool = False,
    mod_to_file: Mapping[str, str] | None = None,
    producer_surface_cache: dict[str, tuple[str, Any]] | None = None,
) -> list[ContractFinding]:
    """Validate newly introduced/mutated outgoing Python calls (imported, aliased, same-file)."""
    from blastradius.contract_checks import ContractFinding, _binds_cleanly, _extract_py_sigs
    from blastradius.contract_removal_lattice import (
        index_module_unsafe_bindings,
        lookup_unsafe_binding,
    )
    from blastradius.contract_outgoing_flow import (
        collect_py_outgoing_calls,
        inspect_py_producer_surface,
    )

    try:
        new_tree = ast.parse(new_src)
    except SyntaxError:
        return []
    old_tree: ast.Module | None = None
    if old_src:
        try:
            old_tree = ast.parse(old_src)
        except SyntaxError:
            old_tree = None

    new_sym_map = new_aliases.get(edited_file, {})
    old_sym_map = old_aliases.get(edited_file, {})
    new_mod_map = (new_module_aliases or {}).get(edited_file, {})
    old_mod_map = (old_module_aliases or {}).get(edited_file, {})

    used_prods = (
        {pf for pf, _ in new_sym_map.values()}
        | {pf for pf, _ in old_sym_map.values()}
        | set(new_mod_map.values())
        | set(old_mod_map.values())
    )
    all_prods = {pf: producer_sources[pf] for pf in used_prods if pf in producer_sources}
    new_local_defs: dict[str, str] = {}
    old_local_defs: dict[str, str] = {}
    if same_file_check:
        sf_sigs, _ = _extract_py_sigs(new_src)
        new_local_defs = {
            fn.split(".", 1)[0]: edited_file
            for fn in sf_sigs
            if fn.split(".", 1)[0] not in new_sym_map
        }
        all_prods[edited_file] = new_src
        if old_src:
            osf_sigs, _ = _extract_py_sigs(old_src)
            old_local_defs = {
                fn.split(".", 1)[0]: edited_file
                for fn in osf_sigs
                if fn.split(".", 1)[0] not in old_sym_map
            }

    prod_surfaces: dict[str, Any] = {}
    for pf, psrc in all_prods.items():
        if producer_surface_cache is not None and pf != edited_file:
            hit = producer_surface_cache.get(pf)
            if hit is not None and hit[0] == psrc:
                prod_surfaces[pf] = hit[1]
                continue
        surf = inspect_py_producer_surface(psrc, pf, mod_to_file)
        prod_surfaces[pf] = surf
        if producer_surface_cache is not None and pf != edited_file:
            producer_surface_cache[pf] = (psrc, surf)
    if same_file_check and old_src:
        old_sf_sigs, old_sf_inelig = _extract_py_sigs(old_src)
    else:
        old_sf_sigs, old_sf_inelig = {}, {}

    new_calls = collect_py_outgoing_calls(new_tree, new_sym_map, new_mod_map, new_local_defs)
    old_calls = (
        collect_py_outgoing_calls(old_tree, old_sym_map, old_mod_map, old_local_defs)
        if old_tree is not None
        else []
    )

    old_broken: Counter[tuple[str, str, str, int, tuple[str, ...]]] = Counter()
    old_all_fps: Counter[tuple[str, str, str, int, tuple[str, ...], bool]] = Counter()
    for o_node, o_scope, o_kind, o_pf, o_orig in old_calls:
        if o_kind != "sym" or o_pf not in prod_surfaces:
            continue
        o_sigs, o_inelig, _, _ = (
            (old_sf_sigs, old_sf_inelig, set(), False)
            if o_pf == edited_file and same_file_check and old_src
            else prod_surfaces[o_pf]
        )
        has_unp = any(isinstance(a, ast.Starred) for a in o_node.args) or any(
            k.arg is None for k in o_node.keywords
        )
        o_kws = tuple(k.arg for k in o_node.keywords if k.arg is not None)
        old_all_fps[(o_pf, o_scope, o_orig, len(o_node.args), o_kws, has_unp)] += 1
        if o_orig in o_sigs and o_orig not in o_inelig and not has_unp:
            ok, _ = _binds_cleanly(o_sigs[o_orig], len(o_node.args), o_kws)
            if not ok:
                old_broken[(o_pf, o_scope, o_orig, len(o_node.args), o_kws)] += 1

    unsafe_indexed = index_module_unsafe_bindings(new_tree)
    findings: list[ContractFinding] = []
    for node, scope, kind, prod_file, orig in new_calls:
        ln = int(getattr(node, "lineno", 0))
        if kind in ("ambig", "del"):
            findings.append(
                ContractFinding(
                    "python_signature",
                    "indeterminate",
                    edited_file,
                    ln,
                    orig,
                    {"file": edited_file},
                )
            )
            continue
        if prod_file not in prod_surfaces:
            continue
        is_same = prod_file == edited_file
        if not is_same:
            orig_root = orig.split(".", 1)[0]
            root_nm = next(
                (loc for loc, (t, o) in new_sym_map.items() if t == prod_file and o == orig_root),
                orig_root,
            )
            # Only check import-level unsafe bindings here;
            # sequential assignment rebinds are handled directly by collect_py_outgoing_calls.
            imp_unsafe = lookup_unsafe_binding(unsafe_indexed, root_nm)
            if imp_unsafe in ("star_import", "conditional_import", "multiple_imports"):
                has_unp = any(isinstance(a, ast.Starred) for a in node.args) or any(
                    k.arg is None for k in node.keywords
                )
                kws = tuple(k.arg for k in node.keywords if k.arg is not None)
                fp_all = (prod_file, scope, orig, len(node.args), kws, has_unp)
                if old_tree is not None and old_all_fps[fp_all] > 0:
                    old_all_fps[fp_all] -= 1
                    continue
                findings.append(
                    ContractFinding(
                        "python_signature", "indeterminate", edited_file, ln, imp_unsafe,
                        {"function": orig, "producer_file": prod_file},
                    )
                )
                continue

        prod_sigs, prod_inelig, non_sig, is_dyn = prod_surfaces[prod_file]
        ev = {"function": orig, "producer_file": prod_file}
        has_unp = any(isinstance(a, ast.Starred) for a in node.args) or any(
            k.arg is None for k in node.keywords
        )
        kws = tuple(k.arg for k in node.keywords if k.arg is not None)
        fp_all = (prod_file, scope, orig, len(node.args), kws, has_unp)

        if orig in prod_inelig:
            if old_tree is not None and old_all_fps[fp_all] > 0:
                old_all_fps[fp_all] -= 1
                continue
            findings.append(
                ContractFinding(
                    "python_signature", "indeterminate", edited_file, ln, prod_inelig[orig], ev
                )
            )
        elif orig not in prod_sigs:
            if is_dyn or orig in non_sig or "." in orig:
                continue
            if old_tree is not None and old_all_fps[fp_all] > 0:
                old_all_fps[fp_all] -= 1
                findings.append(
                    ContractFinding(
                        "python_signature", "indeterminate", edited_file, ln,
                        f"pre_existing_missing_symbol {orig!r} in {prod_file}", ev,
                    )
                )
            else:
                findings.append(
                    ContractFinding(
                        "python_signature", "confirmed_break", edited_file, ln,
                        f"missing symbol {orig!r} in {prod_file}", ev,
                    )
                )
        elif has_unp:
            if old_tree is not None and old_all_fps[fp_all] > 0:
                old_all_fps[fp_all] -= 1
                continue
            findings.append(
                ContractFinding(
                    "python_signature", "indeterminate", edited_file, ln, "call_unpacking", ev
                )
            )
        else:
            new_ok, new_err = _binds_cleanly(prod_sigs[orig], len(node.args), kws)
            fp_brk = (prod_file, scope, orig, len(node.args), kws)
            if new_ok:
                if not (is_same and suppress_same_file_compat):
                    findings.append(
                        ContractFinding(
                            "python_signature", "compatible", edited_file, ln,
                            "signature_compatible", ev,
                        )
                    )
            elif old_tree is not None and old_broken[fp_brk] > 0:
                old_broken[fp_brk] -= 1
                findings.append(
                    ContractFinding(
                        "python_signature", "indeterminate", edited_file, ln,
                        "pre_existing_mismatch", ev,
                    )
                )
            else:
                findings.append(
                    ContractFinding(
                        "python_signature", "confirmed_break", edited_file, ln, new_err, ev
                    )
                )
    return findings
