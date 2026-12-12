"""Regression tests for v1.3.0 PR 3 contract counterexamples and wrapper tracing."""

from __future__ import annotations

from pathlib import Path

import pytest

from blastradius.blast import compute_blast_radius
from blastradius.graph import build_graph
from blastradius.http_wrapper_trace import trace_http_wrapper_calls
from blastradius.indexer import index_repo
from blastradius.resolver import resolve_references


def _write(repo: Path, rel: str, text: str) -> Path:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def test_http_wrapper_trace_resolves_adapter_transport_fetch_and_del(tmp_path: Path) -> None:
    """api.get('/assets') and api.del('/items/1') resolve via 3-hop adapter->transport->fetch."""
    repo = tmp_path / "repo"
    _write(
        repo,
        "frontend/package.json",
        '{"name": "web", "version": "1.0.0"}\n',
    )
    _write(
        repo,
        "frontend/src/transport.ts",
        (
            'const API_PREFIX = "/api";\n'
            "export async function request(method: string, path: string) {\n"
            "  return fetch(API_PREFIX + path, { method });\n"
            "}\n"
        ),
    )
    _write(
        repo,
        "frontend/src/client.ts",
        (
            'import { request } from "./transport";\n'
            "export const api = {\n"
            '  get: (path: string) => request("GET", path),\n'
            '  del: (path: string) => request("del", path),\n'
            "};\n"
        ),
    )
    _write(
        repo,
        "frontend/src/page.tsx",
        (
            'import { api } from "./client";\n'
            "export async function loadPage() {\n"
            '  const a = await api.get("/assets");\n'
            '  const b = await api.del("/items/1");\n'
            "  return [a, b];\n"
            "}\n"
        ),
    )
    _write(
        repo,
        "backend/app.py",
        (
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n"
            '@app.get("/api/assets")\n'
            "def list_assets():\n    return []\n"
            '@app.delete("/api/items/1")\n'
            "def delete_item():\n    return {}\n"
        ),
    )

    file_facts = index_repo(repo)
    res = resolve_references(file_facts, repo_root=repo)
    graph = build_graph(res, file_facts, repo_root=repo)

    client_eps = [
        (ep.method, ep.path, ep.file, ep.line)
        for ep in res.extra_client_endpoints
        if ep.file == "frontend/src/page.tsx"
    ]
    assert ("GET", "/api/assets", "frontend/src/page.tsx", 3) in client_eps
    assert ("DELETE", "/api/items/1", "frontend/src/page.tsx", 4) in client_eps

    # Also verify blast radius links backend/app.py -> frontend/src/page.tsx
    affected = compute_blast_radius("backend/app.py", [3], graph)
    assert any(a["file"] == "frontend/src/page.tsx" for a in affected.get("affected", []))


def test_http_wrapper_trace_abstains_on_dynamic_url_and_spread(tmp_path: Path) -> None:
    """Dynamic fetch template URLs and spread args return indeterminate with zero false edges."""
    repo = tmp_path / "repo"
    _write(repo, "frontend/package.json", '{"name": "web"}\n')
    _write(
        repo,
        "frontend/src/client.ts",
        (
            "export async function request(method: string, path: string) {\n"
            '  return fetch("/api" + path, { method });\n'
            "}\n"
            "export const api = {\n"
            '  get: (path: string) => request("GET", path),\n'
            "};\n"
        ),
    )
    _write(
        repo,
        "frontend/src/dynamic.ts",
        (
            'import { api } from "./client";\n'
            "export function run(baseUrl: string, dynamicPath: string, args: [string]) {\n"
            "  fetch(`${baseUrl}${dynamicPath}`);\n"
            "  api.get(...args);\n"
            "}\n"
        ),
    )

    file_facts = index_repo(repo)
    res = resolve_references(file_facts, repo_root=repo)
    traced = trace_http_wrapper_calls(
        file_facts,
        lambda src, mod: "frontend/src/client.ts" if mod == "./client" else None,
        repo_root=repo,
    )
    indet = [c for c in traced if c.file == "frontend/src/dynamic.ts"]
    assert len(indet) == 2
    assert all(c.status == "indeterminate" for c in indet)
    assert res.extra_client_endpoints == ()


def test_python_signature_counterexamples_and_abstentions() -> None:
    """Stable-binding breaks, compatible defaults, and rebound/*args abstentions."""
    from blastradius.contract_checks import check_python_signature_contracts

    old_prod = "def render(item):\n    return str(item)\n"
    new_req_kw = "def render(item, *, theme):\n    return f'{item}:{theme}'\n"
    new_default = "def render(item, theme='light'):\n    return f'{item}:{theme}'\n"

    consumers = {
        "view_ok.py": "from mod import render\ndef show(x):\n    return render(x)\n",
        "view_rebound.py": (
            "from mod import render\nrender = fallback\ndef show(x):\n    return render(x)\n"
        ),
        "view_star.py": "from mod import render\ndef show(xs):\n    return render(*xs)\n",
    }
    aliases = {f: {"render": ("mod.py", "render")} for f in consumers}

    breaks = check_python_signature_contracts("mod.py", old_prod, new_req_kw, consumers, aliases)
    by_file = {f.file: f for f in breaks}
    assert by_file["view_ok.py"].status == "confirmed_break"
    assert by_file["view_ok.py"].line == 3
    assert by_file["view_rebound.py"].status == "indeterminate"
    assert by_file["view_star.py"].status == "indeterminate"

    compat = check_python_signature_contracts(
        "mod.py",
        old_prod,
        new_default,
        {"view_ok.py": consumers["view_ok.py"]},
        {"view_ok.py": aliases["view_ok.py"]},
    )
    assert len(compat) == 1
    assert compat[0].status == "compatible"


def test_jsx_prop_counterexamples_and_observations() -> None:
    """Closed TSX breaks, local destructuring OK, untyped JSX observation, spread abstains."""
    from blastradius.contract_checks import check_jsx_prop_contracts

    old_tsx = (
        "interface Props { label: string }\n"
        "export function Card({ label }: Props) { return <div>{label}</div>; }\n"
    )
    new_tsx_renamed = (
        "interface Props { title: string }\n"
        "export function Card({ title }: Props) { return <div>{title}</div>; }\n"
    )
    new_tsx_local_rename = (
        "interface Props { label: string }\n"
        "export function Card({ label: title }: Props) { return <div>{title}</div>; }\n"
    )
    new_tsx_forward_ref = (
        "export const Card = forwardRef((props: { title: string }, ref) => <div />);\n"
    )

    consumers = {
        "Page.tsx": (
            'import { Card } from "./Card";\n'
            'export function Page() { return <Card label="x" />; }\n'
        ),
        "Spread.tsx": (
            'import { Card } from "./Card";\n'
            "export function Spread(p: any) { return <Card {...p} />; }\n"
        ),
    }
    imps = {f: {"Card": ("Card.tsx", "Card")} for f in consumers}

    res_break = check_jsx_prop_contracts("Card.tsx", old_tsx, new_tsx_renamed, consumers, imps)
    by_f = {f.file: f for f in res_break}
    assert by_f["Page.tsx"].status == "confirmed_break"
    assert by_f["Spread.tsx"].status == "indeterminate"

    res_local = check_jsx_prop_contracts(
        "Card.tsx",
        old_tsx,
        new_tsx_local_rename,
        {"Page.tsx": consumers["Page.tsx"]},
        {"Page.tsx": imps["Page.tsx"]},
    )
    assert res_local[0].status == "compatible"

    res_fwd = check_jsx_prop_contracts(
        "Card.tsx",
        old_tsx,
        new_tsx_forward_ref,
        {"Page.tsx": consumers["Page.tsx"]},
        {"Page.tsx": imps["Page.tsx"]},
    )
    assert res_fwd[0].status == "indeterminate"

    old_jsx = "export function Card({ label }) { return <div>{label}</div>; }\n"
    new_jsx = "export function Card({ title }) { return <div>{title}</div>; }\n"
    res_obs = check_jsx_prop_contracts(
        "Card.jsx",
        old_jsx,
        new_jsx,
        {"Page.jsx": consumers["Page.tsx"]},
        {"Page.jsx": {"Card": ("Card.jsx", "Card")}},
    )
    assert len(res_obs) == 1
    assert res_obs[0].kind == "unused_prop_observation"
    assert res_obs[0].status == "indeterminate"


def test_http_contract_diff_catches_unchanged_call_in_edited_file_and_mixed_scope(
    tmp_path: Path,
) -> None:
    """HTTP diffing catches broken calls in edited files and preserves mixed scope."""
    from blastradius.contract_checks import (
        ContractFinding,
        check_http_contract_diffs,
        summarize_contract_findings,
    )
    from blastradius.verify_checks import run_repo_contract_checks

    repo = tmp_path / "repo"
    _write(repo, "frontend/package.json", '{"name": "web"}\n')
    _write(
        repo,
        "frontend/src/page.tsx",
        (
            "// edited comment line\n"
            "export async function load() {\n"
            '  return fetch("/api/assets");\n'
            "}\n"
        ),
    )
    _write(
        repo,
        "backend/app.py",
        (
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n"
            '@app.get("/api/v2/assets")\n'
            "def list_assets():\n    return []\n"
        ),
    )
    old_backend = (
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        '@app.get("/api/assets")\n'
        "def list_assets():\n    return []\n"
    )
    old_page = 'export async function load() {\n  return fetch("/api/assets");\n}\n'

    res = run_repo_contract_checks(
        repo,
        baseline_sources={"backend/app.py": old_backend, "frontend/src/page.tsx": old_page},
    )
    assert res["overall_status"] == "confirmed_break"
    assert any(
        f["status"] == "confirmed_break"
        and f["file"] == "frontend/src/page.tsx"
        and f["line"] == 3
        for f in res["findings"]
    )

    # Coordinated update -> compatible
    _write(
        repo,
        "frontend/src/page.tsx",
        'export async function load() {\n  return fetch("/api/v2/assets");\n}\n',
    )
    res_ok = run_repo_contract_checks(
        repo,
        baseline_sources={"backend/app.py": old_backend, "frontend/src/page.tsx": old_page},
    )
    assert res_ok["overall_status"] == "compatible"

    # Pre-existing mismatch (unmatched in both baseline and current) -> no confirmed_break
    _write(
        repo,
        "frontend/src/legacy.tsx",
        'export async function legacy() {\n  return fetch("/api/unmounted");\n}\n',
    )
    res_pre = run_repo_contract_checks(
        repo,
        baseline_sources={"backend/app.py": old_backend, "frontend/src/page.tsx": old_page},
    )
    assert res_pre["overall_status"] == "compatible"

    # Mixed result: 1 confirmed_break + 2 indeterminate preserves unknown_scope_count == 2
    mixed = summarize_contract_findings(
        [
            ContractFinding("http_contract", "confirmed_break", "a.tsx", 1, "broken", {}),
            ContractFinding("http_contract", "indeterminate", "b.tsx", 2, "ambiguous", {}),
            ContractFinding("http_contract", "indeterminate", "c.tsx", 3, "dynamic", {}),
        ]
    )
    assert mixed["overall_status"] == "confirmed_break"
    assert mixed["checked_scope_count"] == 1
    assert mixed["unknown_scope_count"] == 2
    assert check_http_contract_diffs is not None


def test_docs_byte_identical_and_cli_check_exit_codes(tmp_path: Path) -> None:
    """SKILL.md & output-schema.md stay identical; `blastradius check` exits 1/0."""
    import json
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    assert (root / "SKILL.md").read_bytes() == (
        root / "src" / "blastradius" / "resources" / "SKILL.md"
    ).read_bytes()
    assert (root / "references" / "output-schema.md").read_bytes() == (
        root / "src" / "blastradius" / "resources" / "references" / "output-schema.md"
    ).read_bytes()

    base = tmp_path / "base"
    repo = tmp_path / "repo"
    for d in (base, repo):
        _write(d, "pyproject.toml", '[project]\nname = "chk"\n')
        _write(d, "consumer.py", "from prod import fn\ndef run():\n    return fn(1)\n")
    _write(base, "prod.py", "def fn(a):\n    return a\n")
    _write(repo, "prod.py", "def fn(a, *, b):\n    return a + b\n")

    env = dict(os.environ, PYTHONPATH=str(root / "src"))
    proc_fail = subprocess.run(
        [
            sys.executable,
            "-m",
            "blastradius.cli",
            "check",
            "--repo",
            str(repo),
            "--baseline",
            str(base),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc_fail.returncode == 1
    payload = json.loads(proc_fail.stdout)
    assert payload["overall_status"] == "confirmed_break"
    assert any(
        f["file"] == "consumer.py" and f["status"] == "confirmed_break"
        for f in payload["findings"]
    )

    _write(repo, "consumer.py", "from prod import fn\ndef run():\n    return fn(1, b=2)\n")
    proc_ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "blastradius.cli",
            "check",
            "--repo",
            str(repo),
            "--baseline",
            str(base),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc_ok.returncode == 0
    payload_ok = json.loads(proc_ok.stdout)
    assert payload_ok["overall_status"] == "compatible"
    assert payload_ok["checks_summary"] == {
        "typecheck": "skipped", "tests": "skipped", "contract_checks": "passed",
        "diff_containment": "skipped", "change_classification": "skipped",
    }


@pytest.mark.parametrize("suffix", ["/item", ""])
def test_mounted_router_prefix_change_breaks_in_full_compact_and_cli(
    tmp_path: Path, suffix: str
) -> None:
    """Changing include_router /v1 -> /v2 breaks /v1/item in full, compact, and CLI."""
    import os
    import subprocess
    import sys
    from blastradius.server import run_verify_edit_impact

    base = tmp_path / "base"
    repo = tmp_path / "repo"
    for d, pfx in ((base, "/v1"), (repo, "/v2")):
        _write(d, "pyproject.toml", '[project]\nname = "mnt"\n')
        _write(
            d,
            "backend/routes.py",
            (
                "from fastapi import APIRouter\nrouter = APIRouter()\n"
                f'@router.get("{suffix}")\ndef get_item():\n    return {{}}\n'
            ),
        )
        _write(
            d,
            "backend/app.py",
            (
                "from fastapi import FastAPI\nfrom backend.routes import router\n"
                f'app = FastAPI()\napp.include_router(router, prefix="{pfx}")\n'
            ),
        )
        _write(d, "frontend/package.json", '{"name":"web"}\n')
        _write(
            d,
            "frontend/src/page.tsx",
            f'export function load() {{ return fetch("/v1{suffix}"); }}\n',
        )

    # Verify via CLI check
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root / "src"))
    proc = subprocess.run(
        [
            sys.executable, "-m", "blastradius.cli", "check",
            "--repo", str(repo), "--baseline", str(base), "--json",
        ],
        capture_output=True, text=True, env=env, check=False,
    )
    assert proc.returncode == 1

    # Also verify via run_verify_edit_impact in full & compact modes (with git or diff_text)
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=False)
    subprocess.run(
        ["git", "config", "user.email", "t@t.com"], cwd=repo, capture_output=True, check=False
    )
    subprocess.run(
        ["git", "config", "user.name", "T"], cwd=repo, capture_output=True, check=False
    )
    _write(
        repo,
        "backend/app.py",
        (
            "from fastapi import FastAPI\nfrom backend.routes import router\n"
            'app = FastAPI()\napp.include_router(router, prefix="/v1")\n'
        ),
    )
    subprocess.run(["git", "add", "."], cwd=repo, capture_output=True, check=False)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, capture_output=True, check=False)
    _write(
        repo,
        "backend/app.py",
        (
            "from fastapi import FastAPI\nfrom backend.routes import router\n"
            'app = FastAPI()\napp.include_router(router, prefix="/v2")\n'
        ),
    )

    full_v = run_verify_edit_impact(
        filepath="backend/app.py", repo_path=str(repo), run_typecheck=False
    )
    comp_v = run_verify_edit_impact(
        filepath="backend/app.py",
        repo_path=str(repo),
        run_typecheck=False,
        output_profile="compact",
    )
    for vres in (full_v, comp_v):
        cc = vres["contract_checks"]
        assert cc["overall_status"] == "confirmed_break"
        assert any(
            f["status"] == "confirmed_break" and f["file"] == "frontend/src/page.tsx"
            for f in cc["findings"]
        )


    # A coordinated client migration restores the empty and nonempty collection routes.
    _write(repo, "frontend/src/page.tsx",
           f'export function load() {{ return fetch("/v2{suffix}"); }}\n')
    from blastradius.verify_checks import run_repo_contract_checks

    coordinated = run_repo_contract_checks(repo, baseline_dir=base)
    assert coordinated["overall_status"] == "compatible"


def test_ambiguous_two_service_health_drop_stays_indeterminate() -> None:
    """When /health is ambiguous across svc A and B, dropping from A stays indeterminate."""
    from blastradius.contract_checks import check_http_contract_diffs
    from blastradius.indexer import ContractEndpoint
    from blastradius.service_ownership import OwnershipIndex

    idx = OwnershipIndex()
    idx.service_roots = frozenset({"svc_a", "svc_b"})
    idx.file_service = {"svc_a/app.py": "svc_a", "svc_b/app.py": "svc_b"}
    idx.frontend_root_of_file = {"web/p.tsx": "web"}

    ep_a = ContractEndpoint("http", "server", "GET", "/health", "a.h", "svc_a/app.py", 1)
    ep_b = ContractEndpoint("http", "server", "GET", "/health", "b.h", "svc_b/app.py", 1)
    client = ContractEndpoint("http", "client", "GET", "/health", "w.p", "web/p.tsx", 2)

    findings = check_http_contract_diffs((ep_a, ep_b), (ep_b,), (client,), idx)
    assert len(findings) == 1
    assert findings[0].status == "indeterminate"


def test_deleted_producer_and_missing_baseline_handling(tmp_path: Path) -> None:
    """Deleted producer breaks; changed producer with no baseline is indeterminate."""
    import os
    import subprocess
    import sys
    from blastradius.verify_checks import run_repo_contract_checks

    base = tmp_path / "base"
    repo = tmp_path / "repo"
    for d in (base, repo):
        _write(d, "pyproject.toml", '[project]\nname = "delp"\n')
        _write(d, "consumer.py", "from p import f\ndef run():\n    return f(1)\n")
    _write(base, "p.py", "def f(x):\n    return x\n")

    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root / "src"))
    proc = subprocess.run(
        [
            sys.executable, "-m", "blastradius.cli", "check",
            "--repo", str(repo), "--baseline", str(base), "--strict",
        ],
        capture_output=True, text=True, env=env, check=False,
    )
    assert proc.returncode == 1

    # Changed Python producer with no baseline -> indeterminate, unknown_scope_count >= 1
    nobase = tmp_path / "nobase"
    _write(nobase, "pyproject.toml", '[project]\nname = "nb"\n')
    _write(nobase, "p.py", "def f(x, y):\n    return x + y\n")
    res = run_repo_contract_checks(nobase, changed_files={"p.py"})
    assert res["overall_status"] == "indeterminate"
    assert res["unknown_scope_count"] >= 1


def test_python_local_shadowing_and_jsx_children_and_http_guards(tmp_path: Path) -> None:
    """Phase 2: lambda/for shadowing, JSX children, TS receiver shadowing, and ordered spread."""
    from blastradius.contract_checks import check_python_signature_contracts
    from blastradius.http_wrapper_trace import trace_http_wrapper_calls
    from blastradius.indexer import index_repo
    from blastradius.jsx_contract_checks import check_jsx_prop_contracts

    # 1. Python lambda / for-loop local shadowing -> 0 confirmed_break
    old_p = "def f(x):\n    return x\n"
    new_p = "def f(x, *, theme):\n    return f'{x}:{theme}'\n"
    c_src = (
        "from mod import f\n"
        "def run(callbacks):\n"
        "    g = lambda f: f(1)\n"
        "    for f in callbacks:\n"
        "        f(1)\n"
        "    return g\n"
    )
    py_findings = check_python_signature_contracts(
        "mod.py", old_p, new_p, {"c.py": c_src}, {"c.py": {"f": ("mod.py", "f")}}
    )
    assert all(f.status != "confirmed_break" for f in py_findings)

    # 2. JSX children supplied between tags -> not reported as missing children
    old_tsx = (
        "interface Props { x: string; children: string }\n"
        "export function Card({ x, children }: Props) { return <div>{x}{children}</div>; }\n"
    )
    jsx_c = (
        'import { Card } from "./Card";\n'
        'export function Page() { return <Card x="ok">text</Card>; }\n'
    )
    jsx_findings = check_jsx_prop_contracts(
        "Card.tsx",
        old_tsx,
        old_tsx,
        {"Page.tsx": jsx_c},
        {"Page.tsx": {"Card": ("Card.tsx", "Card")}},
    )
    assert len(jsx_findings) == 1
    assert jsx_findings[0].status == "compatible"

    # 3 & 4. TS parameter shadowing `api` & trailing spread `{ method: "GET", ...options }`
    repo = tmp_path / "tsrepo"
    _write(repo, "frontend/package.json", '{"name": "web"}\n')
    _write(
        repo,
        "frontend/src/client.ts",
        (
            "export async function req(p: string, options: any) {\n"
            '  return fetch("/api" + p, { method: "GET", ...options });\n'
            "}\n"
            "export const api = {\n"
            '  del: (p: string) => req(p, {}),\n'
            "};\n"
        ),
    )
    _write(
        repo,
        "frontend/src/use.ts",
        (
            'import { api } from "./client";\n'
            "export function run(api: any) {\n"
            '  return api.del("/wrong");\n'
            "}\n"
            "export function realCall() {\n"
            '  return api.del("/real");\n'
            "}\n"
        ),
    )
    facts = index_repo(repo)
    traced = trace_http_wrapper_calls(
        facts,
        lambda sf, mod: "frontend/src/client.ts" if mod == "./client" else None,
        repo_root=repo,
    )
    assert not any(t.path == "/api/wrong" and t.status == "resolved" for t in traced)
    assert any(
        t.path == "/api/real" and t.status == "resolved" and t.method == "GET" for t in traced
    )
    assert not any(t.path == "/api/wrong" for t in traced)


def test_unreadable_utf8_baseline_emits_valid_json_without_crash(tmp_path: Path) -> None:
    """Invalid UTF-8 bytes in a baseline .py file emit valid JSON with unknown_scope_count >= 1."""
    import json
    import os
    import subprocess
    import sys

    base = tmp_path / "base"
    repo = tmp_path / "repo"
    for d in (base, repo):
        _write(d, "pyproject.toml", '[project]\nname = "badutf8"\n')
    (base / "mod.py").write_bytes(b"\xff\xfe\x00\x00bad")
    _write(repo, "mod.py", "def ok():\n    return 1\n")

    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root / "src"))
    proc = subprocess.run(
        [
            sys.executable, "-m", "blastradius.cli", "check",
            "--repo", str(repo), "--baseline", str(base), "--json",
        ],
        capture_output=True, text=True, env=env, check=False,
    )
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["overall_status"] == "indeterminate"
    assert data["unknown_scope_count"] == 1
    assert "Traceback" not in proc.stderr

@pytest.mark.parametrize(("opts", "method"), [
    ("{ ...opts, headers }", "GET"),
    ('{ ...opts, method: "POST" }', "POST"),
    ('{ method: "GET", ...extras }', None),
    ("{ method: selectVerb() }", None),
])
def test_adapter_method_evidence(tmp_path: Path, opts: str, method: str | None) -> None:
    _write(tmp_path, "client.ts",
           "function send(p: string, opts: any) { return fetch(`/api${p}`, " + opts + "); }\n"
           'const api = { get: (p: string) => send(p, {method: "GET"}) };\n'
           'api.get("/records");\n')
    calls = trace_http_wrapper_calls(index_repo(tmp_path), lambda *_: None, tmp_path)
    call, = [c for c in calls if c.receiver == "api.get"]
    if method:
        assert (call.status, call.method, call.path) == ("resolved", method, "/api/records")
    else:
        assert call.status == "indeterminate"


def test_empty_contract_scope_is_not_applicable() -> None:
    from blastradius.contract_checks import summarize_contract_findings

    result = summarize_contract_findings([])
    assert result["overall_status"] == "not_applicable"
    assert result["applicable"] is False
    assert result["checks_summary"]["contract_checks"] == "not_applicable"


def test_template_literal_path_slot_lowering_and_soundness(tmp_path: Path) -> None:
    """Parameterized fetch/wrapper template literals match FastAPI routes and abstain safely."""
    from blastradius.verify_checks import run_repo_contract_checks

    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", '[project]\nname = "tpl"\n')
    _write(repo, "frontend/package.json", '{"name": "web"}\n')
    _write(
        repo,
        "frontend/src/client.ts",
        (
            "export async function request(method: string, path: string) {\n"
            '  return fetch("/api" + path, { method });\n'
            "}\n"
            "export const api = {\n"
            '  get: (path: string) => request("GET", path),\n'
            '  getPat: (id: string) => request("GET", `/user/${id}/pats`),\n'
            "};\n"
        ),
    )
    _write(
        repo,
        "frontend/src/pats.ts",
        (
            'import { api } from "./client";\n'
            "export function loadPats(id: string) {\n"
            "  return fetch(`/api/user/${id}/pats`);\n"
            "}\n"
            "export function loadItems(item: { id: string }, n: number) {\n"
            "  return fetch(`/api/items/${item.id}?limit=${n}`);\n"
            "}\n"
            "export function viaWrapper(id: string, patId: string) {\n"
            "  void api.get(`/user/${id}/pats`);\n"
            "  return api.getPat(patId);\n"
            "}\n"
        ),
    )
    old_backend = (
        "from fastapi import APIRouter, FastAPI\n"
        "router = APIRouter()\n"
        '@router.get("/api/user/{user_id}/pats")\n'
        "def get_pats(user_id: str):\n    return []\n"
        '@router.get("/api/items/{item_id}")\n'
        "def get_item(item_id: str):\n    return {}\n"
        "app = FastAPI()\n"
        "app.include_router(router)\n"
    )
    _write(repo, "backend/app.py", old_backend)

    # Baseline match: graph links api_contract edges and blast radius reaches pats.ts
    facts = index_repo(repo)
    res = resolve_references(facts, repo_root=repo)
    graph = build_graph(res, facts, repo_root=repo)
    blast = compute_blast_radius("backend/app.py", [4], graph, repo_root=repo)
    assert any(a["file"] == "frontend/src/pats.ts" for a in blast.get("affected", []))

    compat = run_repo_contract_checks(
        repo, persist_cache=False, baseline_sources={"backend/app.py": old_backend}
    )
    assert compat["overall_status"] == "compatible", compat

    # Rename /api/user/{user_id}/pats -> /api/v2/user/{user_id}/pats -> catches exact line
    new_backend = old_backend.replace("/api/user/{user_id}/pats", "/api/v2/user/{user_id}/pats")
    _write(repo, "backend/app.py", new_backend)
    broken = run_repo_contract_checks(
        repo, persist_cache=False, baseline_sources={"backend/app.py": old_backend}
    )
    assert broken["overall_status"] == "confirmed_break", broken
    break_lines = {
        (f["file"], f["line"])
        for f in broken["findings"]
        if f["status"] == "confirmed_break"
    }
    assert ("frontend/src/pats.ts", 3) in break_lines
    assert ("frontend/src/pats.ts", 9) in break_lines
    assert ("frontend/src/pats.ts", 10) in break_lines
    assert ("frontend/src/pats.ts", 6) not in break_lines

    # Soundness controls: dynamic leading origin, multi-segment / un-delimited slots,
    # dynamic method, unknown spreads, and non-literal URL stay indeterminate (0 false breaks).
    _write(
        repo,
        "frontend/src/unsafe.ts",
        (
            "declare function chooseMethod(): string;\n"
            "export function run(\n"
            "  baseUrl: string, seg: string, a: string, b: string, rest: string,\n"
            "  url: string, unknownOpts: Record<string, unknown>, id: string,\n"
            ") {\n"
            "  void fetch(`${baseUrl}/user/pats`);\n"
            "  void fetch(`/${seg}/pats`);\n"
            "  void fetch(`/api/${a}${b}/pats`);\n"
            "  void fetch(`/api${rest}`);\n"
            "  void fetch(url);\n"
            "  void fetch(`/api/items/${id}`, { method: chooseMethod() });\n"
            '  void fetch("/api/items", { method: "GET", ...unknownOpts });\n'
            "}\n"
        ),
    )
    unsafe_res = run_repo_contract_checks(
        repo, persist_cache=False, baseline_sources={"backend/app.py": old_backend}
    )
    unsafe_findings = [f for f in unsafe_res["findings"] if f["file"] == "frontend/src/unsafe.ts"]
    assert len(unsafe_findings) == 7
    assert all(f["status"] == "indeterminate" for f in unsafe_findings)


def test_next_config_rewrite_prefix_stripping_app_scoped_and_evidence(tmp_path: Path) -> None:
    """next.config.* /api/:path* -> /:path* links and breaks cleanly while staying app-scoped."""
    from blastradius.verify_checks import run_repo_contract_checks

    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", '[project]\nname = "rw"\n')
    _write(repo, "web/package.json", '{"name": "web"}\n')
    _write(
        repo,
        "web/next.config.js",
        (
            "module.exports = {\n"
            "  async rewrites() {\n"
            "    return [\n"
            '      { source: "/api/:path*", destination: "/:path*" },\n'
            "    ];\n"
            "  },\n"
            "};\n"
        ),
    )
    _write(
        repo,
        "web/src/pats.tsx",
        (
            "export async function listPats(id: string) {\n"
            '  const a = await fetch("/api/user/pats");\n'
            "  const b = await fetch(`/api/user/${id}/pats`);\n"
            "  return [a, b];\n"
            "}\n"
        ),
    )
    _write(repo, "web_other/package.json", '{"name": "web_other"}\n')
    _write(
        repo,
        "web_other/next.config.ts",
        (
            "const INTERNAL_URL = process.env.INTERNAL_URL;\n"
            "export default {\n"
            "  async rewrites() {\n"
            "    return [\n"
            '      { source: "/proxy/:path*", destination: `${INTERNAL_URL}/:path*` },\n'
            "    ];\n"
            "  },\n"
            "};\n"
        ),
    )
    _write(
        repo,
        "web_other/src/other.ts",
        (
            "export function other() {\n"
            '  void fetch("/api/user/pats");\n'
            '  return fetch("/proxy/user/pats");\n'
            "}\n"
        ),
    )

    old_backend = (
        "from fastapi import APIRouter, FastAPI\n"
        "router = APIRouter()\n"
        '@router.get("/user/pats")\n'
        "def list_pats():\n    return []\n"
        '@router.get("/user/{user_id}/pats")\n'
        "def get_pat(user_id: str):\n    return {}\n"
        "app = FastAPI()\n"
        "app.include_router(router)\n"
    )
    _write(repo, "backend/app.py", old_backend)

    facts = index_repo(repo)
    res = resolve_references(facts, repo_root=repo)
    # web_other must NOT receive web's /api/:path* -> /:path* rewrite
    other_paths = {
        e.path for e in res.extra_client_endpoints if e.file == "web_other/src/other.ts"
    }
    assert "/user/pats" in other_paths  # from web_other's own /proxy/:path* -> /:path*
    # Verify /api/user/pats in web_other was NOT rewritten to /user/pats
    other_lines = {
        (e.line, e.path) for e in res.extra_client_endpoints if e.file == "web_other/src/other.ts"
    }
    assert (2, "/user/pats") not in other_lines
    assert (3, "/user/pats") in other_lines

    graph = build_graph(res, facts, repo_root=repo)
    blast = compute_blast_radius("backend/app.py", [4], graph, repo_root=repo)
    assert any(a["file"] == "web/src/pats.tsx" for a in blast.get("affected", []))

    # Rename /user/pats -> /user/pats-v2 -> catches web/src/pats.tsx:2 with next.config.js evidence
    new_backend = old_backend.replace('"/user/pats"', '"/user/pats-v2"')
    _write(repo, "backend/app.py", new_backend)
    broken = run_repo_contract_checks(
        repo, persist_cache=False, baseline_sources={"backend/app.py": old_backend}
    )
    assert broken["overall_status"] == "confirmed_break", broken
    web_break = next(
        f
        for f in broken["findings"]
        if f["file"] == "web/src/pats.tsx" and f["line"] == 2 and f["status"] == "confirmed_break"
    )
    rw_ev = web_break["evidence"]["rewrite"]
    assert rw_ev["config_file"] == "web/next.config.js"
    assert rw_ev["source"] == "/api/:path*"
    assert rw_ev["destination"] == "/:path*"
    assert rw_ev["original_path"] == "/api/user/pats"


def test_fastapi_static_prefix_and_1hop_mount_helper(tmp_path: Path) -> None:
    """1-hop FastAPI mount helper + static prefix constants mount routes in baseline & current."""
    from blastradius.verify_checks import run_repo_contract_checks

    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", '[project]\nname = "mh"\n')
    _write(repo, "backend/config.py", 'GLOBAL_PREFIX = "/api"\n')
    _write(
        repo,
        "backend/routing.py",
        (
            "from fastapi import APIRouter, FastAPI\n"
            "from backend.config import GLOBAL_PREFIX\n"
            'def register_router(app: FastAPI, router: APIRouter, prefix: str = "") -> None:\n'
            "    app.include_router(router, prefix=GLOBAL_PREFIX + prefix)\n"
        ),
    )
    old_pat = (
        "from fastapi import APIRouter\n"
        'router = APIRouter(prefix="/user")\n'
        '@router.get("/pats")\n'
        "def list_pats():\n    return []\n"
    )
    _write(repo, "backend/pat_api.py", old_pat)
    _write(
        repo,
        "backend/main.py",
        (
            "from fastapi import FastAPI\n"
            "from backend.pat_api import router as pat_router\n"
            "from backend.routing import register_router\n"
            "app = FastAPI()\n"
            "register_router(app, pat_router)\n"
        ),
    )
    _write(repo, "frontend/package.json", '{"name": "web"}\n')
    _write(
        repo,
        "frontend/src/page.tsx",
        'export function load() { return fetch("/api/user/pats"); }\n',
    )

    facts = index_repo(repo)
    res = resolve_references(facts, repo_root=repo)
    route_paths = {
        ep.path for eps in res.resolved_routes.values() for ep in eps
    }
    assert "/api/user/pats" in route_paths

    compat = run_repo_contract_checks(
        repo, persist_cache=False, baseline_sources={"backend/pat_api.py": old_pat}
    )
    assert compat["overall_status"] == "compatible", compat

    new_pat = old_pat.replace('"/pats"', '"/pats-v2"')
    _write(repo, "backend/pat_api.py", new_pat)
    broken = run_repo_contract_checks(
        repo, persist_cache=False, baseline_sources={"backend/pat_api.py": old_pat}
    )
    assert broken["overall_status"] == "confirmed_break", broken
    assert any(
        f["file"] == "frontend/src/page.tsx"
        and f["line"] == 1
        and f["status"] == "confirmed_break"
        for f in broken["findings"]
    )

    # os.getenv without static default OR with conflicting env writes must abstain cleanly
    env_repo = tmp_path / "env_repo"
    _write(env_repo, "pyproject.toml", '[project]\nname = "env"\n')
    _write(
        env_repo,
        "app.py",
        (
            "import os\n"
            "from fastapi import APIRouter, FastAPI\n"
            'DYN = os.getenv("NO_DEFAULT")\n'
            "r1 = APIRouter(prefix=DYN)\n"
            '@r1.get("/items")\n'
            "def items():\n    return []\n"
            "app = FastAPI()\n"
            "app.include_router(r1)\n"
        ),
    )
    env_res = resolve_references(index_repo(env_repo), repo_root=env_repo)
    assert env_res.resolved_routes.get(("app.py", 6, "app.items")) == []
    assert any("unresolved dynamic prefix" in w for w in env_res.warnings)


def test_env_default_assumption_conflicting_env_and_next_config_limits(tmp_path: Path) -> None:
    """Static os.getenv default emits assumption; conflicting write abstains; >1MiB ignored."""
    from blastradius.config_io import MAX_CONFIG_BYTES
    from blastradius.extractors.nextjs_helpers import load_contained_next_rewrites

    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", '[project]\nname = "env2"\n')
    _write(
        repo,
        "app.py",
        (
            "import os\n"
            "from fastapi import APIRouter, FastAPI\n"
            'API_PREFIX = os.getenv("API_PREFIX", "")\n'
            'def mount_with_prefix(a: FastAPI, r: APIRouter, prefix: str = "") -> None:\n'
            "    a.include_router(r, prefix=API_PREFIX + prefix)\n"
            "r1 = APIRouter()\n"
            '@r1.get("/user/pats")\n'
            "def pats():\n    return []\n"
            "app = FastAPI()\n"
            "mount_with_prefix(app, r1)\n"
        ),
    )
    res = resolve_references(index_repo(repo), repo_root=repo)
    assert {ep.path for eps in res.resolved_routes.values() for ep in eps} == {"/user/pats"}
    assert any("assumed static default" in w and "API_PREFIX" in w for w in res.warnings)

    # Conflicting env write -> abstains instead of fabricating certainty
    _write(repo, "override.py", 'import os\nos.environ["API_PREFIX"] = "/admin"\n')
    res_conflict = resolve_references(index_repo(repo), repo_root=repo)
    assert res_conflict.resolved_routes.get(("app.py", 8, "app.pats")) == []

    # Oversized next.config.js (> 1 MiB) is rejected cleanly by config_io containment/size check
    big_cfg = repo / "web" / "next.config.js"
    big_cfg.parent.mkdir(parents=True, exist_ok=True)
    big_cfg.write_bytes(b"export default {};\n" + b" " * MAX_CONFIG_BYTES)
    assert load_contained_next_rewrites(repo, big_cfg) == []


def test_tsx_idiomatic_closed_props_and_external_extends_abstention(tmp_path: Path) -> None:
    """Resolve export default/interface/React.FC/1-hop types; abstain on external extends."""
    from blastradius.repo_contract_checks import run_repo_contract_checks

    # 1. export default function Card({ label }: CardProps) with separate export interface
    r1 = tmp_path / "default_fn_repo"
    old_card1 = (
        "export interface CardProps {\n  label: string;\n}\n"
        "export default function Card({ label }: CardProps) {\n  return <div>{label}</div>;\n}\n"
    )
    new_card1 = (
        "export interface CardProps {\n  title: string;\n}\n"
        "export default function Card({ title }: CardProps) {\n  return <div>{title}</div>;\n}\n"
    )
    _write(r1, "pyproject.toml", '[project]\nname = "tsx1"\n')
    _write(r1, "src/Card.tsx", new_card1)
    _write(
        r1,
        "src/Page.tsx",
        'import Card from "./Card";\nexport function Page() { return <Card label="ok" />; }\n',
    )
    res1 = run_repo_contract_checks(r1, baseline_sources={"src/Card.tsx": old_card1})
    assert res1["overall_status"] == "confirmed_break"
    assert any(
        f["kind"] == "jsx_props"
        and f["status"] == "confirmed_break"
        and f["file"] == "src/Page.tsx"
        for f in res1["findings"]
    )

    # 2. const Card: React.FC<CardProps> + 1-hop import type { CardProps } from "./types"
    # + closed local interface BaseCardProps extends, edited only in types.ts
    r2 = tmp_path / "fc_imported_types_repo"
    old_types = (
        "interface BaseCardProps {\n  id: string;\n}\n"
        "export interface CardProps extends BaseCardProps {\n  label: string;\n}\n"
    )
    new_types = (
        "interface BaseCardProps {\n  id: string;\n}\n"
        "export interface CardProps extends BaseCardProps {\n  title: string;\n}\n"
    )
    _write(r2, "pyproject.toml", '[project]\nname = "tsx2"\n')
    _write(r2, "src/types.ts", new_types)
    _write(
        r2,
        "src/Card.tsx",
        'import type { CardProps } from "./types";\n'
        "export const Card: React.FC<CardProps> = ({ id, title }) => <div>{id}{title}</div>;\n",
    )
    _write(
        r2,
        "src/Page.tsx",
        'import { Card } from "./Card";\n'
        'export function Page() { return <Card id="1" label="ok" />; }\n',
    )
    res2 = run_repo_contract_checks(r2, baseline_sources={"src/types.ts": old_types})
    assert res2["overall_status"] == "confirmed_break"
    assert any(
        f["kind"] == "jsx_props"
        and f["status"] == "confirmed_break"
        and f["file"] == "src/Page.tsx"
        for f in res2["findings"]
    )

    # 3. interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> -> abstain
    r3 = tmp_path / "external_extends_repo"
    old_btn = (
        "import type React from 'react';\n"
        "export interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {\n"
        "  size?: string;\n}\n"
        "export function Button({ size }: ButtonProps) {\n  return <button>{size}</button>;\n}\n"
    )
    new_btn = (
        "import type React from 'react';\n"
        "export interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {\n"
        "  variant: string;\n}\n"
        "export function Button({ variant }: ButtonProps) {\n"
        "  return <button>{variant}</button>;\n}\n"
    )
    _write(r3, "pyproject.toml", '[project]\nname = "tsx3"\n')
    _write(r3, "src/Button.tsx", new_btn)
    _write(
        r3,
        "src/Page.tsx",
        'import { Button } from "./Button";\n'
        'export function Page() { return <Button size="sm" />; }\n',
    )
    res3 = run_repo_contract_checks(r3, baseline_sources={"src/Button.tsx": old_btn})
    assert res3["overall_status"] == "indeterminate"
    assert all(f["status"] != "confirmed_break" for f in res3["findings"])
    assert any(
        f["kind"] == "jsx_props" and f["status"] == "indeterminate"
        and f["reason"] == "unresolved_props_type"
        for f in res3["findings"]
    )

    # 4. React.FC with ...rest spread & index signature abstain with 0 false breaks
    from blastradius.jsx_contract_checks import check_jsx_prop_contracts

    rest_old = (
        "export type CardProps = { label: string };\n"
        "export const Card: React.FC<CardProps> = ({ label, ...rest }) => "
        "<div {...rest}>{label}</div>;\n"
    )
    rest_new = (
        "export type CardProps = { title: string };\n"
        "export const Card: React.FC<CardProps> = ({ title, ...rest }) => "
        "<div {...rest}>{title}</div>;\n"
    )
    idx_old = (
        "export interface CardProps { label: string; [k: string]: unknown }\n"
        "export function Card({ label }: CardProps) { return <div />; }\n"
    )
    idx_new = (
        "export interface CardProps { title: string; [k: string]: unknown }\n"
        "export function Card({ title }: CardProps) { return <div />; }\n"
    )
    c_src = 'import { Card } from "./Card";\nexport function P() { return <Card label="x" />; }\n'
    imps = {"P.tsx": {"Card": ("Card.tsx", "Card")}}
    for o_src, n_src in ((rest_old, rest_new), (idx_old, idx_new)):
        out = check_jsx_prop_contracts("Card.tsx", o_src, n_src, {"P.tsx": c_src}, imps)
        assert len(out) == 1 and out[0].status == "indeterminate"


def test_nextjs_redirects_ignored_and_app_router_catchall_proxy_stripping(
    tmp_path: Path,
) -> None:
    """redirects() stay ignored; App Router [...path]/route.ts links & stays indeterminate."""
    import contextlib
    import io
    import json
    import subprocess

    from blastradius import cli, snapshot_service as snapshots
    from blastradius.extractors.nextjs_helpers import load_contained_next_rewrites
    from blastradius.server import run_verify_edit_impact

    repo = tmp_path / "proxy_repo"
    cfg_path = _write(
        repo,
        "web/next.config.js",
        (
            "module.exports = {\n"
            "  async redirects() {\n"
            "    return [\n"
            '      { source: "/legacy/:path*", destination: "/:path*", permanent: true },\n'
            "    ];\n"
            "  },\n"
            "  async rewrites() {\n"
            "    return [\n"
            '      { source: "/v1/:path*", destination: "/:path*" },\n'
            "    ];\n"
            "  },\n"
            "};\n"
        ),
    )
    loaded_rw = load_contained_next_rewrites(repo, cfg_path)
    assert [(rw.source, rw.destination) for rw in loaded_rw] == [
        ("/v1/:path*", "/:path*")
    ]

    _write(repo, "pyproject.toml", '[project]\nname = "proxy_app"\n')
    _write(repo, "web/package.json", '{"name": "web"}\n')
    proxy_route = _write(
        repo,
        "web/src/app/api/[...path]/route.ts",
        (
            "export async function GET(\n"
            "  req: Request, { params }: { params: { path: string[] } }\n"
            ") {\n"
            "  const target = process.env.SERVICE_BASE_URL;\n"
            "  return fetch(`${target}/${params.path.join('/')}`);\n"
            "}\n"
            "export async function DELETE(\n"
            "  req: Request, { params }: { params: { path: string[] } }\n"
            ") {\n"
            "  const target = process.env.SERVICE_BASE_URL;\n"
            "  return fetch(`${target}/${params.path.join('/')}`, { method: 'DELETE' });\n"
            "}\n"
        ),
    )
    _write(
        repo,
        "web/src/components/TokenPanel.tsx",
        (
            "export async function manageTokens(tokenId: string) {\n"
            '  await fetch("/api/access/tokens");\n'
            "  await fetch(`/api/access/tokens/${tokenId}`, { method: 'DELETE' });\n"
            "}\n"
        ),
    )
    old_tokens = (
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        '@router.get("/access/tokens")\n'
        "def list_tokens():\n    return []\n"
        '@router.delete("/access/tokens/{token_id}")\n'
        "def revoke_token(token_id: str):\n    return {}\n"
    )
    _write(repo, "backend/tokens.py", old_tokens)
    _write(
        repo,
        "backend/main.py",
        (
            "from fastapi import FastAPI\n"
            "from backend.tokens import router\n"
            "app = FastAPI()\n"
            "app.include_router(router)\n"
        ),
    )
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "ci@example.com"],
        ["git", "config", "user.name", "CI"],
        ["git", "add", "."],
        ["git", "commit", "-m", "baseline"],
    ):
        subprocess.run(cmd, cwd=repo, check=True, capture_output=True)

    # Confirm static linking & blast reach without Dockerfile EXPOSE.
    assert proxy_route.is_file()
    facts = index_repo(repo)
    res = resolve_references(facts, repo_root=repo)
    proxy_rws = [
        rw for rw in facts["web/src/app/api/[...path]/route.ts"].next_rewrites
    ]
    assert any(
        rw.source == "/api/:path*"
        and rw.destination == "/:path*"
        and rw.file == "web/src/app/api/[...path]/route.ts"
        for rw in proxy_rws
    )
    graph = build_graph(res, facts, repo_root=repo)
    blast = compute_blast_radius("backend/tokens.py", [4], graph, repo_root=repo)
    assert any(a["file"] == "web/src/components/TokenPanel.tsx" for a in blast.get("affected", []))

    # Break both routes and check full, compact, and CLI.
    _write(
        repo,
        "backend/tokens.py",
        old_tokens.replace('"/access/tokens"', '"/access/tokens_v2"').replace(
            '"/access/tokens/{token_id}"', '"/access/tokens_v2/{token_id}"'
        ),
    )
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    full_v = run_verify_edit_impact(
        filepath="backend/tokens.py", modified_lines=[3, 5], run_typecheck=False,
        repo_path=str(repo), output_profile="full",
    )
    compact_v = run_verify_edit_impact(
        filepath="backend/tokens.py", modified_lines=[3, 5], run_typecheck=False,
        repo_path=str(repo), output_profile="compact",
    )
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(["check", "--repo", str(repo), "--json"])
    cli_v = json.loads(buf.getvalue())
    assert rc == 1
    for payload in (full_v["contract_checks"], compact_v["contract_checks"], cli_v):
        assert payload["overall_status"] == "confirmed_break"
        panel_breaks = [
            f
            for f in payload["findings"]
            if f["file"] == "web/src/components/TokenPanel.tsx"
            and f["status"] == "confirmed_break"
        ]
        assert {f["line"] for f in panel_breaks} == {2, 3}
        assert all(
            f["evidence"]["rewrite"]["config_file"] == "web/src/app/api/[...path]/route.ts"
            for f in panel_breaks
        )

    # Repair consumer paths -> confirmed breaks clear.
    _write(
        repo,
        "web/src/components/TokenPanel.tsx",
        (
            "export async function manageTokens(tokenId: string) {\n"
            '  await fetch("/api/access/tokens_v2");\n'
            "  await fetch(`/api/access/tokens_v2/${tokenId}`, { method: 'DELETE' });\n"
            "}\n"
        ),
    )
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    buf_ok = io.StringIO()
    with contextlib.redirect_stdout(buf_ok):
        rc_ok = cli.main(["check", "--repo", str(repo), "--json"])
    cli_ok = json.loads(buf_ok.getvalue())
    assert rc_ok == 0, cli_ok
    assert cli_ok["overall_status"] == "compatible", cli_ok

    # Competing backend services without Dockerfile EXPOSE keep ambiguous path indeterminate.
    alt_repo = tmp_path / "ambig_proxy_repo"
    _write(alt_repo, "pyproject.toml", '[project]\nname = "ambig"\n')
    _write(alt_repo, "web/package.json", '{"name": "web"}\n')
    _write(
        alt_repo,
        "web/src/app/api/[...path]/route.ts",
        (
            "export async function GET(\n"
            "  req: Request, { params }: { params: { path: string[] } }\n"
            ") {\n"
            "  const target = process.env.SERVICE_BASE_URL;\n"
            "  return fetch(`${target}/${params.path.join('/')}`);\n"
            "}\n"
        ),
    )
    _write(
        alt_repo,
        "web/src/panel.ts",
        'export function getTokens() { return fetch("/api/access/tokens"); }\n',
    )
    old_svc_a = (
        "from fastapi import FastAPI\napp = FastAPI()\n"
        '@app.get("/access/tokens")\ndef get_a():\n    return []\n'
    )
    old_svc_b = (
        "from fastapi import FastAPI\napp = FastAPI()\n"
        '@app.get("/access/tokens")\ndef get_b():\n    return []\n'
    )
    _write(alt_repo, "svc_a/app.py", old_svc_a)
    _write(alt_repo, "svc_b/app.py", old_svc_b)
    from blastradius.verify_checks import run_repo_contract_checks

    # Rename svc_a's route while svc_b still exposes /access/tokens: zero false confirmed breaks.
    _write(
        alt_repo,
        "svc_a/app.py",
        old_svc_a.replace('"/access/tokens"', '"/access/tokens_moved"'),
    )
    ambig = run_repo_contract_checks(
        alt_repo, persist_cache=False, baseline_sources={"svc_a/app.py": old_svc_a}
    )
    assert ambig["overall_status"] != "confirmed_break"
    assert ambig["overall_status"] == "indeterminate"


def test_nextjs_proxy_rejects_intervening_dynamic_segments() -> None:
    """Intervening dynamic segments before path.join('/') must abstain rather than strip."""
    from blastradius.ts_parser import parse_ts_source

    rel = "web/src/app/api/[...path]/route.ts"

    def _extract(body: str) -> list[tuple[str, str]]:
        src = (
            "export async function GET(\n"
            "  req: Request, { params }: { params: { path: string[]; tenant: string } }\n"
            ") {\n"
            "  const BACKEND = process.env.SERVICE_BASE_URL || '';\n"
            "  const tenant = params.tenant;\n"
            f"  {body}\n"
            "}\n"
        )
        facts = parse_ts_source(rel, src, src.splitlines())
        return [(rw.source, rw.destination) for rw in facts.next_rewrites]

    # Intervening dynamic expressions or dynamic path segments must abstain (0 strip rules).
    assert _extract("return fetch(`${BACKEND}/${tenant}/${params.path.join('/')}`);") == []
    assert (
        _extract("return fetch(`http://localhost:8080/${tenant}/${params.path.join('/')}`);")
        == []
    )
    assert _extract("return fetch(`/prefix/${tenant}/${params.path.join('/')}`);") == []
    assert (
        _extract('return fetch("http://localhost:8080/" + tenant + "/" + params.path.join("/"));')
        == []
    )

    # Valid leading dynamic origin or static origin before join('/') emits rewrite rules.
    assert _extract("return fetch(`${BACKEND}/${params.path.join('/')}`);") == [
        ("/api/:path*", "/:path*")
    ]
    assert _extract("return fetch(`${BACKEND}/v1/${params.path.join('/')}`);") == [
        ("/api/:path*", "/v1/:path*")
    ]
    assert _extract('return fetch("http://localhost:8080/" + params.path.join("/"));') == [
        ("/api/:path*", "/:path*")
    ]

