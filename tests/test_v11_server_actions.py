"""Tests for Stage 4C (PR 3): Next.js App Router Server Actions.

Covers module-level and inline ``"use server"`` extraction, form/hook/call
bindings, refined client boundary semantics, RPC contract surfaces, combined
Prisma -> action -> client traversal, and cache round-trip at version 10.
"""

from __future__ import annotations

from pathlib import Path

from blastradius.cache import (
    _CACHE_VERSION,
    deserialize_file_facts,
    serialize_file_facts,
)
from blastradius.indexer import index_repo
from blastradius.resolver import resolve_references
from blastradius.server import (
    _graph_cache,
    ensure_graph_state,
    run_get_blast_radius,
    run_get_hidden_contracts,
    run_get_symbol_context,
)


def _write(repo: Path, rel: str, content: str, newline: str = "\n") -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    data = content.replace("\n", newline) if newline != "\n" else content
    target.write_bytes(data.encode("utf-8"))


def _fresh(repo: Path) -> None:
    _graph_cache.clear()
    (repo / ".blastradius").mkdir(parents=True, exist_ok=True)


def test_module_actions_form_hooks_calls_boundary_and_contracts(tmp_path: Path) -> None:
    repo = tmp_path / "server_actions"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='actions'\n")
    _write(
        repo,
        "app/actions.ts",
        '"use server";\n'
        'import { PrismaClient } from "@prisma/client";\n'
        'import { headers } from "next/headers";\n'
        "\n"
        "export async function createOrder(formData: FormData) {\n"
        "  const prisma = new PrismaClient();\n"
        "  void headers();\n"
        "  return prisma.order.create({ data: {} });\n"
        "}\n"
        "\n"
        "export default async function submitDefault() {\n"
        "  return headers();\n"
        "}\n"
        "\n"
        "export const updateOrder = async (id: string) => {\n"
        "  return id;\n"
        "};\n"
        "\n"
        "async function createOrderImpl(id: string) {\n"
        "  return id;\n"
        "}\n"
        "export { createOrderImpl as createOrderAlias };\n",
    )
    _write(
        repo,
        "app/order-form.tsx",
        '"use client";\n'
        'import { useActionState, useFormState, useTransition } from "react";\n'
        'import { createOrder, updateOrder, createOrderAlias } from "./actions";\n'
        'import submitDefault from "./actions";\n'
        "\n"
        "export function OrderForm() {\n"
        "  const [state, formAction] = useActionState(createOrder, null);\n"
        "  const [pending, startTransition] = useTransition();\n"
        "  async function handleSubmit() {\n"
        '    await updateOrder("1");\n'
        "  }\n"
        "  return (\n"
        "    <form action={formAction}>\n"
        "      <button formAction={createOrderAlias}>Alias</button>\n"
        "      <input formAction={submitDefault} />\n"
        '      <button onClick={() => startTransition(() => updateOrder("2"))}>\n'
        "        Transition\n"
        "      </button>\n"
        "    </form>\n"
        "  );\n"
        "}\n"
        "\n"
        "export function LegacyForm() {\n"
        "  const [state, legacyAction] = useFormState(createOrder, null);\n"
        "  return <form action={legacyAction}><button>Legacy</button></form>;\n"
        "}\n",
    )

    facts = index_repo(repo)
    res = resolve_references(facts, repo)
    action_facts = facts["app/actions.ts"]
    assert action_facts.has_use_server is True
    assert action_facts.is_server_module is True  # prisma/next-headers imports
    defs = {d.action_name: d for d in action_facts.server_action_defs}
    assert set(defs) == {
        "createOrder",
        "submitDefault",
        "updateOrder",
        "createOrderAlias",
    }
    assert defs["createOrder"].kind == "module_action"
    assert defs["createOrder"].symbol == "app.actions.createOrder"
    assert defs["submitDefault"].is_default is True
    # Re-export aliases keep the alias name for lookups but target the real
    # implementation symbol so blast traversal reaches the client caller.
    assert defs["createOrderAlias"].symbol == "app.actions.createOrderImpl"
    assert all(d.is_async for d in defs.values())

    edges = {
        (e.source_name, e.source_line, e.target_name)
        for e in res.edges
        if e.edge_type == "server_action"
    }
    form_qn = "app.order-form.OrderForm"
    assert (form_qn, 7, "app.actions.createOrder") in edges  # useActionState
    assert (form_qn, 13, "app.actions.createOrder") in edges  # hook alias -> form
    assert (form_qn, 14, "app.actions.createOrderImpl") in edges  # button alias
    assert (form_qn, 15, "app.actions.submitDefault") in edges  # input
    assert (
        "app.order-form.OrderForm.<locals>.handleSubmit",
        10,
        "app.actions.updateOrder",
    ) in edges
    assert (form_qn, 16, "app.actions.updateOrder") in edges  # startTransition
    assert (
        "app.order-form.LegacyForm",
        24,
        "app.actions.createOrder",
    ) in edges  # useFormState alias -> form

    # Legal client -> "use server" imports must not be boundary violations.
    assert not [
        bv
        for bv in res.boundary_violations
        if "app/actions.ts" in (bv.client_file, bv.server_file)
    ]

    _fresh(repo)
    blast = run_get_blast_radius(
        "app/actions.ts", 5, repo_path=str(repo), change_type="signature"
    )
    assert "error" not in blast, blast
    assert any(
        a["file"] == "app/order-form.tsx" and a["confidence"] == "direct"
        for a in blast["affected"]
    ), blast
    assert any(
        c["kind"] == "api_contract"
        and c["name"] == "RPC server_action://app/actions.ts#createOrder"
        for c in blast["contracts"]
    ), blast["contracts"]
    assert blast["boundary_violations"] == []

    # Modifying the implementation reaches the client that calls the re-export alias.
    blast_impl = run_get_blast_radius(
        "app/actions.ts", 19, repo_path=str(repo), change_type="signature"
    )
    assert "error" not in blast_impl, blast_impl
    assert any(
        a["file"] == "app/order-form.tsx" and a["confidence"] == "direct"
        for a in blast_impl["affected"]
    ), blast_impl

    symbol_ctx = run_get_symbol_context("createOrder", repo_path=str(repo))
    caller_lines = {
        (c["file"], c["line"])
        for c in symbol_ctx["callers"]
        if c["definition"] == "app.actions.createOrder"
    }
    assert ("app/order-form.tsx", 7) in caller_lines
    assert ("app/order-form.tsx", 13) in caller_lines


def test_inline_server_action_resolves_within_server_component(tmp_path: Path) -> None:
    repo = tmp_path / "inline_action"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='inline'\n")
    _write(
        repo,
        "app/page.tsx",
        "export default async function Page() {\n"
        "  async function submitInline(formData: FormData) {\n"
        '    "use server";\n'
        "    return formData;\n"
        "  }\n"
        "  const submitArrow = async (formData: FormData) => {\n"
        '    "use server";\n'
        "    return formData;\n"
        "  };\n"
        "  return (\n"
        "    <form action={submitInline}>\n"
        "      <button formAction={submitArrow}>Arrow</button>\n"
        "    </form>\n"
        "  );\n"
        "}\n",
    )

    facts = index_repo(repo)
    res = resolve_references(facts, repo)
    defs = {d.action_name: d for d in facts["app/page.tsx"].server_action_defs}
    assert set(defs) == {"submitInline", "submitArrow"}
    assert defs["submitInline"].kind == "inline_action"
    assert defs["submitInline"].symbol == "app.page.Page.<locals>.submitInline"
    assert defs["submitInline"].is_exported is False
    assert defs["submitArrow"].kind == "inline_action"
    assert defs["submitArrow"].symbol == "app.page.Page.<locals>.submitArrow"

    edges = [e for e in res.edges if e.edge_type == "server_action"]
    assert len(edges) == 2
    assert {e.target_name for e in edges} == {
        "app.page.Page.<locals>.submitInline",
        "app.page.Page.<locals>.submitArrow",
    }
    assert all(e.source_file == e.target_file == "app/page.tsx" for e in edges)
    assert res.boundary_violations == ()


def test_negative_boundaries_still_flag_server_only_and_directive_mixes(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "boundaries"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='boundaries'\n")
    _write(
        repo,
        "app/actions.ts",
        '"use server";\n'
        'import { prisma } from "./db";\n'
        "export async function createOrder() {\n"
        "  return prisma.order.findMany();\n"
        "}\n",
    )
    _write(
        repo,
        "app/db.ts",
        'import { PrismaClient } from "@prisma/client";\n'
        "export const prisma = new PrismaClient();\n",
    )
    _write(
        repo,
        "app/good-form.tsx",
        '"use client";\n'
        'import { createOrder } from "./actions";\n'
        "export function GoodForm() {\n"
        "  return <form action={createOrder}><button>Go</button></form>;\n"
        "}\n",
    )
    _write(
        repo,
        "app/bad-form.tsx",
        '"use client";\n'
        'import { prisma } from "./db";\n'
        "export function BadForm() {\n"
        "  return <div>{String(prisma)}</div>;\n"
        "}\n",
    )
    _write(
        repo,
        "app/inline-conflict.tsx",
        '"use client";\n'
        "export function InlineConflict() {\n"
        "  async function act() {\n"
        '    "use server";\n'
        "    return 1;\n"
        "  }\n"
        "  return <div>{String(act)}</div>;\n"
        "}\n",
    )
    _write(
        repo,
        "app/top-level-conflict.tsx",
        '"use client";\n'
        '"use server";\n'
        "export function TopLevelConflict() {\n"
        "  return null;\n"
        "}\n",
    )

    facts = index_repo(repo)
    res = resolve_references(facts, repo)
    violations = {
        (bv.client_file, bv.server_file, bv.reason, bv.severity)
        for bv in res.boundary_violations
    }
    assert (
        "app/bad-form.tsx",
        "app/db.ts",
        "Client component imports server-only module",
        "high",
    ) in violations
    conflict_reason = (
        "Client component cannot contain top-level or inline 'use server' directives"
    )
    assert ("app/inline-conflict.tsx", "app/inline-conflict.tsx", conflict_reason, "high") in (
        violations
    )
    assert (
        "app/top-level-conflict.tsx",
        "app/top-level-conflict.tsx",
        conflict_reason,
        "high",
    ) in violations
    assert not [
        bv
        for bv in res.boundary_violations
        if bv.client_file == "app/good-form.tsx" and bv.server_file == "app/actions.ts"
    ]


def test_prisma_to_server_action_to_client_two_hop(tmp_path: Path) -> None:
    repo = tmp_path / "combined"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='combined'\n")
    _write(
        repo,
        "prisma/schema.prisma",
        "model Order {\n"
        "  id    Int @id @default(autoincrement())\n"
        "  total Int\n"
        '  @@map("orders")\n'
        "}\n",
    )
    _write(
        repo,
        "app/db.ts",
        'import { PrismaClient } from "@prisma/client";\n'
        "export const prisma = new PrismaClient();\n",
    )
    _write(
        repo,
        "app/actions.ts",
        '"use server";\n'
        'import { prisma } from "./db";\n'
        "\n"
        "export async function createOrder(total: number) {\n"
        "  return prisma.order.create({ data: { total } });\n"
        "}\n",
    )
    _write(
        repo,
        "app/order-form.tsx",
        '"use client";\n'
        'import { createOrder } from "./actions";\n'
        "export function OrderForm() {\n"
        "  return <form action={createOrder}><button>Go</button></form>;\n"
        "}\n",
    )

    _fresh(repo)
    blast = run_get_blast_radius(
        "prisma/schema.prisma", 2, repo_path=str(repo), change_type="signature"
    )
    assert "error" not in blast, blast
    by_file = {a["file"]: a for a in blast["affected"]}
    assert by_file["app/actions.ts"]["function"] == "createOrder"
    assert by_file["app/actions.ts"]["confidence"] == "direct"
    assert by_file["app/order-form.tsx"]["confidence"] == "via-import"

    contracts = {
        (c["kind"], c["name"]) for c in run_get_hidden_contracts(repo_path=str(repo))["contracts"]
    }
    assert ("db_table", "orders") in contracts
    assert ("api_contract", "RPC server_action://app/actions.ts#createOrder") in contracts


def test_cache_round_trip_version_10_and_crlf_bom_parity(tmp_path: Path) -> None:
    base = tmp_path / "base"
    crlf = tmp_path / "crlf_bom"
    source = (
        '"use server";\n'
        'import { PrismaClient } from "@prisma/client";\n'
        "\n"
        "export async function createOrder(formData: FormData) {\n"
        "  const prisma = new PrismaClient();\n"
        "  return prisma.order.create({ data: {} });\n"
        "}\n"
    )
    client = (
        '"use client";\n'
        'import { createOrder } from "./actions";\n'
        "export function OrderForm() {\n"
        "  return <form action={createOrder}><button>Go</button></form>;\n"
        "}\n"
    )
    for repo, newline in ((base, "\n"), (crlf, "\r\n")):
        repo.mkdir()
        _write(repo, "pyproject.toml", "[project]\nname='cache'\n", newline=newline)
        if newline == "\r\n":
            target = repo / "app" / "actions.ts"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(
                b"\xef\xbb\xbf" + source.encode("utf-8").replace(b"\n", b"\r\n")
            )
            client_target = repo / "app" / "order-form.tsx"
            client_target.write_bytes(
                b"\xef\xbb\xbf" + client.encode("utf-8").replace(b"\n", b"\r\n")
            )
        else:
            _write(repo, "app/actions.ts", source)
            _write(repo, "app/order-form.tsx", client)

    _fresh(base)
    graph_base, _, _ = ensure_graph_state(base)
    _fresh(crlf)
    graph_crlf, _, _ = ensure_graph_state(crlf)

    base_action = graph_base._file_facts["app/actions.ts"]
    crlf_action = graph_crlf._file_facts["app/actions.ts"]
    assert base_action.has_use_server is True
    assert crlf_action.has_use_server is True
    assert serialize_file_facts(base_action) == serialize_file_facts(crlf_action)

    from blastradius.cache import load_cache
    from blastradius.cache_codec import CACHE_MAGIC, decode_binary_payload

    raw_bytes = (crlf / ".blastradius" / "cache.bin").read_bytes()
    assert decode_binary_payload(raw_bytes, CACHE_MAGIC, _CACHE_VERSION) is not None
    assert _CACHE_VERSION == 12
    loaded_files = load_cache(crlf)
    payload = loaded_files["app/actions.ts"]["facts"]
    assert payload["has_use_server"] is True
    assert payload["server_action_defs"]
    roundtrip = deserialize_file_facts(payload)
    assert roundtrip.has_use_server is True
    assert roundtrip.server_action_defs == crlf_action.server_action_defs
    assert roundtrip.server_action_defs[0].action_name == "createOrder"
    assert roundtrip.server_action_defs[0].line == 4

    client_payload = loaded_files["app/order-form.tsx"]["facts"]
    client_roundtrip = deserialize_file_facts(client_payload)
    assert client_roundtrip.server_action_refs == graph_crlf._file_facts[
        "app/order-form.tsx"
    ].server_action_refs
    assert client_roundtrip.server_action_refs[0].trigger_kind == "form_action"
    assert client_roundtrip.server_action_refs[0].line == 4

    # Deterministic: re-indexing the same CRLF/BOM repo yields byte-identical cache.
    cached_bytes = (crlf / ".blastradius" / "cache.bin").read_bytes()
    _fresh(crlf)
    ensure_graph_state(crlf)
    cached_again = (crlf / ".blastradius" / "cache.bin").read_bytes()
    assert cached_bytes == cached_again


def test_barrel_reexport_and_skipped_hook_destructuring(tmp_path: Path) -> None:
    repo = tmp_path / "barrel_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='barrel'\n")
    _write(
        repo,
        "app/actions.ts",
        '"use server";\n'
        "export async function submitOrder(id: string) {\n"
        "  return id;\n"
        "}\n",
    )
    _write(
        repo,
        "app/barrel.ts",
        'export * from "./actions";\n',
    )
    _write(
        repo,
        "app/client.tsx",
        '"use client";\n'
        'import { useActionState } from "react";\n'
        'import { submitOrder } from "./barrel";\n'
        "export function BarrelForm() {\n"
        "  const [, formAction] = useActionState(submitOrder, null);\n"
        "  return <form action={formAction}><button>Go</button></form>;\n"
        "}\n",
    )
    _fresh(repo)
    res = resolve_references(index_repo(repo), repo)
    edges = {(e.source_line, e.target_name, e.edge_type) for e in res.edges}
    assert (5, "app.actions.submitOrder", "server_action") in edges
    assert (6, "app.actions.submitOrder", "server_action") in edges
    assert res.boundary_violations == ()
