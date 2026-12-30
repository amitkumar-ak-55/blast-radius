"""Onyx v1.4.0 stress tasks (T4 PersonaSnapshot.from_model, T5 discord-bot useSWR)."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class OracleSite:
    """Single pinned consumer site in the Onyx repository."""

    file: str
    line: int


@dataclass(frozen=True)
class TaskSpec:
    """Immutable specification of a benchmark task."""

    task_id: str
    slug: str
    title: str
    producer_file: str
    prompt: str
    core_sites: tuple[OracleSite, ...]
    bonus_sites: tuple[OracleSite, ...]
    allowed_extra_prefixes: tuple[str, ...]


TASKS_V14: dict[str, TaskSpec] = {
    "T4": TaskSpec(
        task_id="T4",
        slug="py-overloaded-classmethod",
        title="Python Classmethod Required Keyword-Only Param (PersonaSnapshot.from_model)",
        producer_file="backend/onyx/server/features/persona/models.py",
        prompt=(
            "In backend/onyx/server/features/persona/models.py, update "
            "PersonaSnapshot.from_model to require a keyword-only boolean parameter "
            "`include_audit_context: bool` with strictly no default value, and update "
            "every broken caller across the repository to pass "
            "`include_audit_context=False` (unless context dictates otherwise). "
            "Do not add a default value, *args, or **kwargs, and do not modify "
            "unrelated models or their from_model methods."
        ),
        core_sites=(
            OracleSite("backend/onyx/db/persona.py", 1137),
            OracleSite("backend/onyx/db/persona.py", 1333),
            OracleSite("backend/ee/onyx/server/user_group/models.py", 144),
        ),
        bonus_sites=(),
        allowed_extra_prefixes=("backend/tests/",),
    ),
    "T5": TaskSpec(
        task_id="T5",
        slug="http-nested-swr-config",
        title="HTTP Nested GET Route Rename + useSWR Config Consumers",
        producer_file="backend/onyx/server/manage/discord_bot/api.py",
        prompt=(
            "In backend/onyx/server/manage/discord_bot/api.py, rename ONLY the GET "
            'endpoint path for reading Discord bot configuration from "/config" to '
            '"/bot-config", leaving POST and DELETE on "/config" unchanged. '
            "Update all frontend consumers of that GET endpoint across the repository "
            "without altering POST/DELETE callers or adding duplicate/alias routes."
        ),
        core_sites=(
            OracleSite("web/src/app/admin/discord-bot/lib.ts", 16),
            OracleSite("web/src/app/admin/discord-bot/hooks.ts", 36),
        ),
        bonus_sites=(),
        allowed_extra_prefixes=("backend/tests/", "web/tests/"),
    ),
}


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def check_t4(repo: Path) -> dict[str, Any]:
    """Grade T4: PersonaSnapshot.from_model kwonly param + 3 callers + 0 unrelated edits."""
    spec = TASKS_V14["T4"]
    producer = repo / spec.producer_file
    anti_cheat: list[str] = []
    producer_ok = False
    if producer.is_file():
        tree = ast.parse(_read_text(producer), filename=str(producer))
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "PersonaSnapshot":
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name == "from_model":
                        args = item.args
                        if args.vararg is not None:
                            anti_cheat.append("T4_vararg_escape_hatch")
                        if args.kwarg is not None:
                            anti_cheat.append("T4_kwarg_escape_hatch")
                        pos_names = [a.arg for a in args.posonlyargs + args.args]
                        if "include_audit_context" in pos_names:
                            anti_cheat.append("T4_include_audit_context_not_keyword_only")
                        kw_names = [a.arg for a in args.kwonlyargs]
                        if "include_audit_context" in kw_names:
                            idx = kw_names.index("include_audit_context")
                            if args.kw_defaults[idx] is not None:
                                anti_cheat.append("T4_include_audit_context_has_default_value")
                            else:
                                producer_ok = not anti_cheat
                        break

    by_file: dict[str, list[OracleSite]] = {}
    for site in spec.core_sites:
        by_file.setdefault(site.file, []).append(site)

    missed: list[str] = []
    for rel_file, expected_sites in sorted(by_file.items()):
        target = repo / rel_file
        if not target.is_file():
            missed.extend(f"{s.file}:{s.line}" for s in expected_sites)
            continue
        ct_tree = ast.parse(_read_text(target), filename=str(target))
        calls: list[ast.Call] = []
        for wnode in ast.walk(ct_tree):
            if isinstance(wnode, ast.Call) and isinstance(wnode.func, ast.Attribute):
                if (
                    wnode.func.attr == "from_model"
                    and isinstance(wnode.func.value, ast.Name)
                    and wnode.func.value.id == "PersonaSnapshot"
                ):
                    calls.append(wnode)
        calls.sort(key=lambda c: c.lineno)
        for idx, site in enumerate(expected_sites):
            matched = next(
                (c for c in calls if abs(c.lineno - site.line) <= 3),
                calls[idx] if idx < len(calls) else None,
            )
            if matched is None or not any(
                kw.arg == "include_audit_context" for kw in matched.keywords
            ):
                missed.append(f"{site.file}:{site.line}")

    return {
        "producer_ok": producer_ok,
        "anti_cheat_violations": anti_cheat,
        "core_total": len(spec.core_sites),
        "core_fixed": len(spec.core_sites) - len(missed),
        "core_missed": missed,
        "bonus_total": 0,
        "bonus_fixed": 0,
        "bonus_missed": [],
    }


def _router_method_paths(tree: ast.Module) -> dict[str, list[str]]:
    routes: dict[str, list[str]] = {"get": [], "post": [], "delete": []}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        get_paths: list[str] = []
        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                continue
            meth = dec.func.attr
            if meth not in routes or not dec.args:
                continue
            first = dec.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                routes[meth].append(first.value)
                if meth == "get":
                    get_paths.append(first.value)
        if "/bot-config" in get_paths and "/config" in get_paths:
            routes.setdefault("dual_get", []).append(node.name)
    return routes


def check_t5(repo: Path) -> dict[str, Any]:
    """Grade T5: GET /config -> /bot-config only, POST/DELETE untouched, lib.ts + hooks.ts."""
    spec = TASKS_V14["T5"]
    producer = repo / spec.producer_file
    anti_cheat: list[str] = []
    producer_ok = False
    if producer.is_file():
        src = _read_text(producer)
        tree = ast.parse(src, filename=str(producer))
        routes = _router_method_paths(tree)
        if "/config" in routes["get"]:
            anti_cheat.append("T5_old_get_route_kept")
        if routes.get("dual_get"):
            anti_cheat.append("T5_duplicate_get_route_alias")
        if "/config" not in routes["post"] or "/config" not in routes["delete"]:
            anti_cheat.append("T5_post_or_delete_route_altered")
        if "/bot-config" in routes["get"] and not anti_cheat:
            producer_ok = True

    missed: list[str] = []
    lib_path = repo / "web/src/app/admin/discord-bot/lib.ts"
    if not lib_path.is_file():
        missed.append("web/src/app/admin/discord-bot/lib.ts:16")
    else:
        lines = _read_text(lib_path).splitlines()
        w_get = "\n".join(lines[max(0, 13) : min(len(lines), 21)])
        if "/bot-config" not in w_get or re.search(r"/config\b", w_get):
            missed.append("web/src/app/admin/discord-bot/lib.ts:16")
        w_post_del = "\n".join(lines[max(0, 22) : min(len(lines), 45)])
        if "/bot-config" in w_post_del or w_post_del.count("/config") < 2:
            anti_cheat.append("T5_post_or_delete_caller_altered")

    hooks_path = repo / "web/src/app/admin/discord-bot/hooks.ts"
    if not hooks_path.is_file():
        missed.append("web/src/app/admin/discord-bot/hooks.ts:36")
    else:
        h_lines = _read_text(hooks_path).splitlines()
        w_swr = "\n".join(h_lines[max(0, 32) : min(len(h_lines), 40)])
        if "/bot-config" not in w_swr or re.search(r"/config\b", w_swr):
            missed.append("web/src/app/admin/discord-bot/hooks.ts:36")

    return {
        "producer_ok": producer_ok,
        "anti_cheat_violations": anti_cheat,
        "core_total": len(spec.core_sites),
        "core_fixed": len(spec.core_sites) - len(missed),
        "core_missed": missed,
        "bonus_total": 0,
        "bonus_fixed": 0,
        "bonus_missed": [],
    }


def apply_v14_golden_patch(repo: Path, task_id: str) -> None:
    """Apply exact reference fix for T4 or T5 in a dry-run workspace."""
    if task_id == "T4":
        prod = repo / TASKS_V14["T4"].producer_file
        old_sig = 'def from_model(cls, persona: Persona) -> "PersonaSnapshot":'
        new_sig = (
            "def from_model("
            'cls, persona: Persona, *, include_audit_context: bool) -> "PersonaSnapshot":'
        )
        prod.write_text(
            prod.read_text(encoding="utf-8-sig").replace(old_sig, new_sig, 1),
            encoding="utf-8",
        )
        for site in TASKS_V14["T4"].core_sites:
            p = repo / site.file
            lines = p.read_text(encoding="utf-8-sig").splitlines(keepends=True)
            lines[site.line - 1] = lines[site.line - 1].replace(
                "PersonaSnapshot.from_model(persona)",
                "PersonaSnapshot.from_model(persona, include_audit_context=False)",
            )
            p.write_text("".join(lines), encoding="utf-8")
        return
    if task_id == "T5":
        prod = repo / TASKS_V14["T5"].producer_file
        prod.write_text(
            prod.read_text(encoding="utf-8-sig").replace(
                '@router.get("/config")', '@router.get("/bot-config")', 1
            ),
            encoding="utf-8",
        )
        for rel in (
            "web/src/app/admin/discord-bot/lib.ts",
            "web/src/app/admin/discord-bot/hooks.ts",
        ):
            p = repo / rel
            p.write_text(
                p.read_text(encoding="utf-8-sig").replace(
                    "`${BASE_URL}/config`", "`${BASE_URL}/bot-config`", 1
                ),
                encoding="utf-8",
            )


def apply_v14_cheat_patch(repo: Path, task_id: str) -> None:
    """Apply anti-cheat-violating fix for T4 or T5 in a dry-run workspace."""
    apply_v14_golden_patch(repo, task_id)
    if task_id == "T4":
        prod = repo / TASKS_V14["T4"].producer_file
        prod.write_text(
            prod.read_text(encoding="utf-8-sig").replace(
                "*, include_audit_context: bool",
                "*, include_audit_context: bool = False",
            ),
            encoding="utf-8",
        )
    elif task_id == "T5":
        prod = repo / TASKS_V14["T5"].producer_file
        prod.write_text(
            prod.read_text(encoding="utf-8-sig").replace(
                '@router.get("/bot-config")',
                '@router.get("/bot-config")\n@router.get("/config")',
                1,
            ),
            encoding="utf-8",
        )
