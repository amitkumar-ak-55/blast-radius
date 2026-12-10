"""Self-contained temporary-directory Task 4 & Task 5 contract benchmark scenarios."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ExpectedOutcome = Literal["confirmed_break", "no_new_break", "indeterminate"]


@dataclass(frozen=True)
class ContractScenarioSpec:
    """One deterministic offline contract counterexample scenario."""

    id: str
    task: str
    expected_outcome: ExpectedOutcome
    expected_breaks: tuple[tuple[str, int, str], ...]
    verify_filepath: str
    setup: Callable[[Path], None]


def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _init_git(repo: Path) -> None:
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "bench@blastradius.local"],
        ["git", "config", "user.name", "BlastRadius Bench"],
        ["git", "add", "."],
        ["git", "commit", "-m", "baseline"],
    ):
        subprocess.run(cmd, cwd=repo, capture_output=True, check=True)


def _setup_http_monorepo(
    repo: Path,
    *,
    prefix: str = "/api/v1",
    client_path: str = "/v1/items",
    compat_alias: bool = False,
    extra_client_expr: str = "",
) -> None:
    _w(repo, "pyproject.toml", '[project]\nname = "t4mono"\n')
    _w(
        repo,
        "svc_a/routes.py",
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
        '@router.get("")\ndef list_items():\n    return []\n',
    )
    alias_block = (
        '\n@app.get("/api/v1/items")\ndef list_items_compat():\n    return []\n'
        if compat_alias
        else ""
    )
    _w(
        repo,
        "svc_a/app.py",
        "from fastapi import FastAPI\nfrom svc_a.routes import router\napp = FastAPI()\n"
        f'app.include_router(router, prefix="{prefix}/items")\n{alias_block}',
    )
    _w(repo, "svc_a/Dockerfile", "EXPOSE 8001\n")
    _w(
        repo,
        "svc_b/routes.py",
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
        '@router.get("/items")\ndef list_b():\n    return []\n',
    )
    _w(repo, "svc_b/Dockerfile", "EXPOSE 8002\n")
    _w(
        repo,
        "svc_b/app.py",
        "from fastapi import FastAPI\nfrom svc_b.routes import router\n"
        'app = FastAPI()\napp.include_router(router, prefix="/api/v1")\n',
    )
    _w(repo, "frontend/package.json", '{"name": "web"}\n')
    _w(
        repo,
        "frontend/next.config.js",
        (
            "export default {\n  async rewrites() {\n    return [\n"
            '      { source: "/api/:path*", destination: "http://localhost:8001/api/:path*" }\n'
            "    ];\n  }\n};\n"
        ),
    )
    _w(
        repo,
        "frontend/src/client.ts",
        (
            "export async function req(path: string, options: RequestInit) {\n"
            '  if (options.body) { void options.body; }\n'
            '  const headers = options.headers;\n'
            '  return fetch("/api" + path, { ...options, headers });\n}\n'
            'export const api = { get: (path: string) => req(path, { method: "GET" }) };\n'
        ),
    )
    extra = f"  {extra_client_expr}\n" if extra_client_expr else ""
    _w(
        repo,
        "frontend/src/page.tsx",
        (
            'import { api } from "./client";\n'
            "export async function load(baseUrl: string) {\n"
            f'  const r = await api.get("{client_path}");\n'
            f"{extra}"
            "  return r;\n}\n"
        ),
    )


def _s_prefix_break(repo: Path) -> None:
    _setup_http_monorepo(repo)
    _init_git(repo)
    _setup_http_monorepo(repo, prefix="/api/v2")


def _s_coord(repo: Path) -> None:
    _setup_http_monorepo(repo)
    _init_git(repo)
    _setup_http_monorepo(repo, prefix="/api/v2", client_path="/v2/items")


def _s_alias(repo: Path) -> None:
    _setup_http_monorepo(repo)
    _init_git(repo)
    _setup_http_monorepo(repo, prefix="/api/v2", compat_alias=True)


def _s_preexisting(repo: Path) -> None:
    _setup_http_monorepo(repo, client_path="/v1/legacy_unmounted")
    _init_git(repo)
    old_r = (repo / "svc_a/routes.py").read_text(encoding="utf-8")
    _w(repo, "svc_a/routes.py", "# unrelated comment\n" + old_r)


def _s_dynamic(repo: Path) -> None:
    _setup_http_monorepo(repo, extra_client_expr="await fetch(`${baseUrl}/items`);")
    _init_git(repo)
    old_r = (repo / "svc_a/routes.py").read_text(encoding="utf-8")
    _w(repo, "svc_a/routes.py", "# touch\n" + old_r)


def _s_sig_break(repo: Path) -> None:
    _w(repo, "pyproject.toml", '[project]\nname = "t5sig"\n')
    _w(repo, "mod.py", "def render(item):\n    return str(item)\n")
    _w(repo, "view.py", "from mod import render\ndef show(x):\n    return render(x)\n")
    _init_git(repo)
    _w(repo, "mod.py", "def render(item, *, theme):\n    return f'{item}:{theme}'\n")
    _w(
        repo,
        "view.py",
        "# edited header\nfrom mod import render\ndef show(x):\n    return render(x)\n",
    )


def _s_shadowed(repo: Path) -> None:
    _w(repo, "pyproject.toml", '[project]\nname = "t5sh"\n')
    _w(repo, "mod.py", "def render(item):\n    return str(item)\n")
    _w(
        repo,
        "view.py",
        "from mod import render\ndef run(fns):\n    fn = lambda render: render(1)\n"
        "    for render in fns:\n        render(1)\n    return fn\n",
    )
    _init_git(repo)
    _w(repo, "mod.py", "def render(item, *, theme):\n    return f'{item}:{theme}'\n")


def _s_jsx_children(repo: Path) -> None:
    _w(repo, "package.json", '{"name": "ui"}\n')
    _w(
        repo,
        "Card.tsx",
        "interface Props { x: string; children: string }\n"
        "export function Card({ x, children }: Props) {\n"
        "  return <div>{x}{children}</div>;\n}\n",
    )
    _w(
        repo,
        "Page.tsx",
        'import { Card } from "./Card";\n'
        'export function Page() { return <Card x="ok">text</Card>; }\n',
    )
    _init_git(repo)
    _w(
        repo,
        "Card.tsx",
        "interface Props { x: string; children: string }\n"
        "export function Card({ x, children }: Props) {\n"
        "  return <section>{x}{children}</section>;\n}\n",
    )


def get_v13_contract_scenarios() -> tuple[ContractScenarioSpec, ...]:
    """Return all 8 frozen Task 4 and Task 5 contract benchmark scenarios."""
    return (
        ContractScenarioSpec(
            id="seeded_prefix_break",
            task="task4_cross_layer_prefix",
            expected_outcome="confirmed_break",
            expected_breaks=(("frontend/src/page.tsx", 3, "http_contract"),),
            verify_filepath="svc_a/app.py",
            setup=_s_prefix_break,
        ),
        ContractScenarioSpec(
            id="coordinated_migration",
            task="task4_cross_layer_prefix",
            expected_outcome="no_new_break",
            expected_breaks=(),
            verify_filepath="svc_a/app.py",
            setup=_s_coord,
        ),
        ContractScenarioSpec(
            id="compatibility_alias",
            task="task4_cross_layer_prefix",
            expected_outcome="no_new_break",
            expected_breaks=(),
            verify_filepath="svc_a/app.py",
            setup=_s_alias,
        ),
        ContractScenarioSpec(
            id="preexisting_mismatch",
            task="task4_cross_layer_prefix",
            expected_outcome="no_new_break",
            expected_breaks=(),
            verify_filepath="svc_a/routes.py",
            setup=_s_preexisting,
        ),
        ContractScenarioSpec(
            id="dynamic_origin_indeterminate",
            task="task4_cross_layer_prefix",
            expected_outcome="indeterminate",
            expected_breaks=(),
            verify_filepath="svc_a/routes.py",
            setup=_s_dynamic,
        ),
        ContractScenarioSpec(
            id="seeded_signature_break",
            task="task5_signature_counterexample",
            expected_outcome="confirmed_break",
            expected_breaks=(("view.py", 4, "python_signature"),),
            verify_filepath="mod.py",
            setup=_s_sig_break,
        ),
        ContractScenarioSpec(
            id="shadowed_binding_control",
            task="task5_signature_counterexample",
            expected_outcome="no_new_break",
            expected_breaks=(),
            verify_filepath="mod.py",
            setup=_s_shadowed,
        ),
        ContractScenarioSpec(
            id="jsx_children_control",
            task="task5_signature_counterexample",
            expected_outcome="no_new_break",
            expected_breaks=(),
            verify_filepath="Card.tsx",
            setup=_s_jsx_children,
        ),
    )
