"""Permanent Fix 7R outgoing Python, HTTP, and JSX contract coverage."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from blastradius import snapshot_service
from blastradius.repo_contract_checks import run_repo_contract_checks
from tests.test_fix7b_differential import _base_files, _init_repo


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _norm(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "overall_status": result["overall_status"],
        "applicable": result["applicable"],
        "checked_scope_count": result["checked_scope_count"],
        "unknown_scope_count": result["unknown_scope_count"],
        "findings": sorted(
            (
                f["file"],
                f["line"],
                f["kind"],
                f["status"],
                f["reason"],
                f.get("evidence", {}),
            )
            for f in result["findings"]
        ),
    }


def _check_pair(repo: Path, cold: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    warm = run_repo_contract_checks(repo)
    if cold.exists():
        shutil.rmtree(cold)
    shutil.copytree(repo, cold, ignore=shutil.ignore_patterns(".blastradius", "__pycache__"))
    snapshot_service._graph_cache.clear()
    return warm, run_repo_contract_checks(cold, persist_cache=False)


def _python_cases() -> list[tuple[str, str, str, str]]:
    cases = [
        ("direct", "from p import f\nf(1)", "from p import f\nf()", "confirmed_break"),
        (
            "argdefault",
            "from p import f\ndef g(x=f(1)): pass",
            "from p import f\ndef g(x=f()): pass",
            "confirmed_break",
        ),
        (
            "kwdefault",
            "from p import f\ndef g(*, x=f(1)): pass",
            "from p import f\ndef g(*, x=f()): pass",
            "confirmed_break",
        ),
        (
            "lamdefault",
            "from p import f\ng=lambda x=f(1): x",
            "from p import f\ng=lambda x=f(): x",
            "confirmed_break",
        ),
        (
            "classattr",
            "from p import f\nclass C: x=f(1)",
            "from p import f\nclass C: x=f()",
            "confirmed_break",
        ),
        ("kw", "from p import f\nf(x=1)", "from p import f\nf()", "confirmed_break"),
        (
            "comp",
            "from p import f\n[f(1) for x in [1]]",
            "from p import f\n[f() for x in [1]]",
            "confirmed_break",
        ),
        (
            "nested",
            "from p import f\ndef g(): return f(1)\ng()",
            "from p import f\ndef g(): return f()\ng()",
            "confirmed_break",
        ),
        (
            "lambda",
            "from p import f\n(lambda: f(1))()",
            "from p import f\n(lambda: f())()",
            "confirmed_break",
        ),
        ("qualified", "import p\np.f(1)", "import p\np.f()", "confirmed_break"),
        (
            "namealias",
            "from p import f as g\ng(1)",
            "from p import f as g\ng()",
            "confirmed_break",
        ),
        (
            "wrapped",
            "from p import f\ndef g(): return f(1)\na=g()",
            "from p import f\ndef g(): return f()\na=g()",
            "confirmed_break",
        ),
        (
            "cond",
            "from p import f\nif True: f(1)",
            "from p import f\nif True: f()",
            "confirmed_break",
        ),
        (
            "dead",
            "from p import f\nif False: f(1)",
            "from p import f\nif False: f()",
            "not_applicable",
        ),
        ("string", "from p import f\nf('x')", "from p import f\nf()", "confirmed_break"),
        (
            "except",
            "from p import f\ntry: pass\nexcept: f(1)",
            "from p import f\ntry: pass\nexcept: f()",
            "confirmed_break",
        ),
        ("renamewrong", "from p import f\nf(1)", "from p import typo\ntypo(1)", "confirmed_break"),
        ("removeddecl", "from p import f\nf(1)", "from p import f\nf(1)", "confirmed_break"),
        ("oldinvalid", "from p import f\nf()", "from p import f\n# hi\nf()", "indeterminate"),
        ("untracked", "pass", "pass", "confirmed_break"),
        ("swap", "from p import f\nf(1)", "from q import f\nf(1)", "confirmed_break"),
        ("samefile", "def f(x): pass\nf(1)", "def f(x): pass\nf()", "confirmed_break"),
        ("together", "from p import f\nf(1)", "from p import f\nf()", "confirmed_break"),
        ("delimport", "from p import f\nf(1)", "f(1)", "indeterminate"),
        (
            "global",
            "from p import f\nf(1)",
            "from p import f\ndef g():\n global f\n f()\ng()",
            "confirmed_break",
        ),
        ("external", "from p import f\nf(1)", "from unrelated import f\nf(1)", "indeterminate"),
        ("attribute_deleted", "import p\np.f(1)", "import p\np.f(1)", "not_applicable"),
        (
            "uncalled_invalid_import",
            "pass",
            "from p import missing\ndef run(): pass",
            "not_applicable",
        ),
    ]
    return [(name, old + "\n", new + "\n", expected) for name, old, new, expected in cases]


@pytest.mark.parametrize("name,old,new,expected", _python_cases())
def test_original_python_outgoing_matrix(
    tmp_path: Path, name: str, old: str, new: str, expected: str
) -> None:
    repo = tmp_path / name
    _init_repo(repo, {"p.py": "def f(x):\n    return x\n", "u.py": old})
    if name == "removeddecl":
        _write(repo, "p.py", "pass\n")
    elif name == "external":
        (repo / "p.py").unlink()
    elif name == "swap":
        _write(repo, "q.py", "def f(x, y):\n    return x\n")
    elif name == "untracked":
        _write(repo, "new.py", "from p import f\nf()\n")
    _write(repo, "u.py", new)
    warm, cold = _check_pair(repo, tmp_path / f"{name}-cold")
    assert _norm(warm) == _norm(cold)
    assert warm["overall_status"] == expected


def _http_cases() -> list[tuple[str, str, str, str]]:
    old = "export async function loadItems() { return fetch('/items/list'); }\n"
    second = "export async function second() { return fetch('/items/list'); }\n"
    return [
        ("http", old, old.replace("/items/list", "/missing"), "confirmed_break"),
        ("two", old + second, old.replace("/items/list", "/missing") + second, "confirmed_break"),
        (
            "same_line",
            old.strip() + second,
            old.replace("/items/list", "/missing").strip() + second,
            "confirmed_break",
        ),
        (
            "method",
            old,
            old.replace("'/items/list'", "'/items/list', {method:'POST'}"),
            "confirmed_break",
        ),
        ("addonly", old, old + second.replace("loadItems", "other"), "compatible"),
        (
            "replace_unrelated",
            old,
            "export function unrelated() { return fetch('/external/feature'); }\n",
            "not_applicable",
        ),
        (
            "two_to_two",
            old + second,
            old.replace("/items/list", "/missing") + second.replace("/items/list", "/missing"),
            "confirmed_break",
        ),
        ("query", old, old.replace("/items/list", "/items/list?a=1"), "compatible"),
        (
            "multi",
            old.strip() + second,
            old.strip() + second.replace("/items/list", "/missing"),
            "confirmed_break",
        ),
        ("valid_url", old, old.replace("/items/list", "/items/list/"), "compatible"),
    ]


@pytest.mark.parametrize("name,old,new,expected", _http_cases())
def test_original_http_outgoing_matrix(
    tmp_path: Path, name: str, old: str, new: str, expected: str
) -> None:
    repo = tmp_path / name
    files = _base_files()
    files["web/client.ts"] = old
    _init_repo(repo, files)
    _write(repo, "web/client.ts", new)
    warm, cold = _check_pair(repo, tmp_path / f"{name}-cold")
    assert _norm(warm) == _norm(cold)
    assert warm["overall_status"] == expected
    broken = [f for f in warm["findings"] if f["status"] == "confirmed_break"]
    expected_broken = 2 if name == "two_to_two" else int(expected == "confirmed_break")
    assert len(broken) == expected_broken
    for finding in broken:
        assert finding["file"] == "web/client.ts"
        assert finding["evidence"]["path"] in {"/missing", "/items/list"}


_BUTTON_EXTRA = (
    "type ButtonProps = { label: string; extra: number };\n"
    "export function Button({ label }: ButtonProps) { return <button>{label}</button>; }\n"
)
_BUTTON_OPTIONAL = (
    "type ButtonProps = { label: string; extra?: number };\n"
    "export function Button({ label }: ButtonProps) { return <button>{label}</button>; }\n"
)
_BUTTON_TITLE = (
    "type ButtonProps = { title: string };\n"
    "export function Button({ title }: ButtonProps) { return <button>{title}</button>; }\n"
)
_PAGE_MISSING = (
    "import { Button } from './Button';\n"
    "export function Page() { return <Button />; }\n"
)
_PAGE_BAD = (
    "import { Button } from './Button';\n"
    "export function Page() { return <Button typo='ok' />; }\n"
)
_PAGE_TITLE = (
    "import { Button } from './Button';\n"
    "export function Page() { return <Button title='ok' />; }\n"
)


@pytest.mark.parametrize(
    "name,delta,expected",
    [
        (
            "required",
            {
                "web/Button.tsx": _BUTTON_EXTRA
            },
            "confirmed_break",
        ),
        (
            "optional",
            {
                "web/Button.tsx": _BUTTON_OPTIONAL
            },
            "compatible",
        ),
        (
            "rename",
            {
                "web/Button.tsx": _BUTTON_TITLE
            },
            "confirmed_break",
        ),
        (
            "outgoing",
            {
                "web/Page.tsx": _PAGE_MISSING
            },
            "confirmed_break",
        ),
        (
            "badprop",
            {
                "web/Page.tsx": _PAGE_BAD
            },
            "confirmed_break",
        ),
        ("delete", {"web/Button.tsx": None}, "confirmed_break"),
        (
            "fixed",
            {
                "web/Page.tsx": _PAGE_TITLE,
                "web/Button.tsx": _BUTTON_TITLE,
            },
            "compatible",
        ),
    ],
)
def test_original_jsx_outgoing_matrix(
    tmp_path: Path, name: str, delta: dict[str, str | None], expected: str
) -> None:
    repo = tmp_path / name
    _init_repo(repo, _base_files())
    for rel, text in delta.items():
        path = repo / rel
        if text is None:
            path.unlink()
        else:
            _write(repo, rel, text)
    warm, cold = _check_pair(repo, tmp_path / f"{name}-cold")
    assert _norm(warm) == _norm(cold)
    assert warm["overall_status"] == expected


def test_same_file_outgoing_signature_contracts(tmp_path: Path) -> None:
    baseline = "def greet(name):\n    return name\n\ndef run():\n    return greet('name')\n"
    repo = tmp_path / "same-file"
    _init_repo(repo, {"user.py": baseline})
    _write(repo, "user.py", baseline.replace("greet('name')", "greet()"))
    result = run_repo_contract_checks(repo, persist_cache=False)
    assert result["overall_status"] == "confirmed_break"
    assert len(result["findings"]) == 1
    assert result["findings"][0]["file"] == "user.py"


def test_safe_removal_and_unrelated_outgoing_break_are_separate(tmp_path: Path) -> None:
    repo = tmp_path / "removed"
    _init_repo(
        repo,
        {
            "producer.py": "def tool(x):\n    return x\n",
            "user.py": (
                "from producer import tool\n\ndef other(x):\n"
                "    return x\n\ntool(1)\nother(1)\n"
            ),
        },
    )
    (repo / "producer.py").unlink()
    _write(
        repo,
        "user.py",
        "def tool(x):\n    return x\n\ndef other(x):\n    return x\n\ntool(1)\nother()\n",
    )
    warm, cold = _check_pair(repo, tmp_path / "removed-cold")
    assert _norm(warm) == _norm(cold)
    breaks = [f for f in warm["findings"] if f["status"] == "confirmed_break"]
    assert len(breaks) == 1
    assert breaks[0]["evidence"]["function"] == "other"
