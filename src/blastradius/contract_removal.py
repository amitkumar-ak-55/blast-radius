"""Explicit verification of removed Python producer dependencies."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from typing import Any

from blastradius.contract_removal_order import (
    collect_unshadowed_uses,
    pre_def_order_issues,
)
from blastradius.contract_removal_scopes import (
    ambiguous_module_binding,
    check_async_and_header_issues,
    find_unbound_local_uses,
)
from blastradius.indexer import FileFacts


def assess_removed_python_dependencies(
    py_consumers: dict[str, str],
    base_sources: dict[str, str],
    base_facts: Mapping[str, FileFacts] | None,
    curr_facts: Mapping[str, FileFacts],
    base_aliases_by_file: dict[str, dict[str, tuple[str, str]]],
    aliases_by_file: dict[str, dict[str, tuple[str, str]]],
    *,
    all_py_sources: Mapping[str, str] | None = None,
) -> tuple[list[Any], int]:
    """Verify consumers whose baseline Python producer import was removed or replaced."""
    from blastradius.contract_checks import ContractFinding, _binds_cleanly, _extract_py_sigs

    if base_facts is None:
        return [], 0

    findings: list[ContractFinding] = []
    assessed_scope = 0
    for cfile in sorted(py_consumers):
        cfacts = curr_facts.get(cfile)
        if cfacts is None or cfacts.parse_status != "ok" or cfile not in base_sources:
            continue
        new_src = py_consumers[cfile]
        if new_src == base_sources[cfile]:
            continue
        base_map = base_aliases_by_file.get(cfile, {})
        curr_map = aliases_by_file.get(cfile, {})
        removed = [
            (loc, prod_file, orig)
            for loc, (prod_file, orig) in sorted(base_map.items())
            if prod_file.endswith(".py") and loc not in curr_map
        ]
        if not removed:
            continue
        try:
            new_tree = ast.parse(new_src)
        except SyntaxError:
            findings.append(
                ContractFinding(
                    "python_signature", "indeterminate", cfile, 1, "syntax_error", {"file": cfile}
                )
            )
            continue
        old_tree: ast.Module | None = None
        try:
            old_tree = ast.parse(base_sources[cfile])
        except SyntaxError:
            old_tree = None
        new_sigs, new_inelig = _extract_py_sigs(new_src)

        for loc, prod_file, orig in removed:
            bf = base_facts.get(prod_file)
            was_func = bf is not None and any(
                d.name == orig and d.kind in ("function", "method") for d in bf.definitions
            )
            old_calls: list[ast.Call] = []
            old_loads: list[int] = []
            if old_tree is not None:
                collect_unshadowed_uses(old_tree, loc, frozenset(), old_calls, old_loads)
            new_calls: list[ast.Call] = []
            new_loads: list[int] = []
            collect_unshadowed_uses(new_tree, loc, frozenset(), new_calls, new_loads)
            if not was_func and not old_calls and not new_calls and not new_loads:
                continue

            ev = {"function": orig, "producer_file": prod_file}
            ambig = ambiguous_module_binding(new_tree, loc) or new_inelig.get(loc)
            if ambig is not None:
                lines = sorted({int(getattr(c, "lineno", 1)) for c in new_calls}) or sorted(
                    set(new_loads)
                ) or [1]
                for ln in lines:
                    findings.append(
                        ContractFinding("python_signature", "indeterminate", cfile, ln, ambig, ev)
                    )
                continue

            unbound_lines = find_unbound_local_uses(new_tree, loc)
            if unbound_lines:
                for ln in unbound_lines:
                    findings.append(
                        ContractFinding(
                            "python_signature", "indeterminate", cfile, ln,
                            "unbound_local_reference", ev,
                        )
                    )
                continue

            if loc in new_sigs:
                order_issues = pre_def_order_issues(
                    new_tree, loc, binds_fn=_binds_cleanly, target_sig=new_sigs[loc]
                )
                extra_issues = check_async_and_header_issues(new_tree, loc, new_calls)
                all_pre = sorted({*order_issues, *extra_issues})
                pre_lines = {ln for ln, _ in all_pre}
                broken = bool(all_pre)
                for ln, rsn in all_pre:
                    findings.append(
                        ContractFinding("python_signature", "indeterminate", cfile, ln, rsn, ev)
                    )
                for call in new_calls:
                    ln = int(getattr(call, "lineno", 0))
                    if ln in pre_lines:
                        continue
                    has_unp = any(isinstance(a, ast.Starred) for a in call.args) or any(
                        k.arg is None for k in call.keywords
                    )
                    if has_unp:
                        findings.append(
                            ContractFinding(
                                "python_signature",
                                "indeterminate",
                                cfile,
                                ln,
                                "call_unpacking",
                                ev,
                            )
                        )
                        broken = True
                        continue
                    kws = tuple(k.arg for k in call.keywords if k.arg is not None)
                    ok, err = _binds_cleanly(new_sigs[loc], len(call.args), kws)
                    if not ok:
                        findings.append(
                            ContractFinding(
                                "python_signature", "indeterminate", cfile, ln, err, ev
                            )
                        )
                        broken = True
                if not broken:
                    assessed_scope += max(1, len(new_calls))
            elif new_calls or new_loads:
                for call in new_calls:
                    ln = int(getattr(call, "lineno", 0))
                    findings.append(
                        ContractFinding(
                            "python_signature",
                            "indeterminate",
                            cfile,
                            ln,
                            "unresolved_call_after_import_removal",
                            ev,
                        )
                    )
                if not new_calls:
                    for ln in sorted(set(new_loads)):
                        findings.append(
                            ContractFinding(
                                "python_signature",
                                "indeterminate",
                                cfile,
                                ln,
                                "unresolved_reference_after_import_removal",
                                ev,
                            )
                        )
            else:
                from blastradius.contract_outgoing_flow import inspect_py_producer_surface

                bad_imp = False
                prod_pool = all_py_sources if all_py_sources is not None else py_consumers
                for st in new_tree.body:
                    if not isinstance(st, ast.ImportFrom) or not st.module:
                        continue
                    for al in st.names:
                        if al.name == "*":
                            continue
                        loc_n = al.asname or al.name
                        if (tgt_entry := curr_map.get(loc_n)) is None:
                            continue
                        tgt_f, tgt_sym = tgt_entry
                        if not tgt_f.endswith(".py") or tgt_f not in prod_pool:
                            continue
                        psigs, pinel, pnon, pdyn = inspect_py_producer_surface(
                            prod_pool[tgt_f], tgt_f
                        )
                        if not pdyn and tgt_sym not in psigs and tgt_sym not in pinel and (
                            tgt_sym not in pnon
                        ):
                            findings.append(
                                ContractFinding(
                                    "python_signature",
                                    "confirmed_break",
                                    cfile,
                                    int(getattr(st, "lineno", 1)),
                                    f"missing symbol {tgt_sym!r} in {tgt_f}",
                                    {"function": tgt_sym, "producer_file": tgt_f},
                                )
                            )
                            bad_imp = True
                if not bad_imp:
                    assessed_scope += 1
    return findings, assessed_scope
