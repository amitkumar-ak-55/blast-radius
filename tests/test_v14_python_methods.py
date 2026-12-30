"""Phase 2 tests: Python class, @classmethod, @staticmethod, and instance method contracts."""

from __future__ import annotations

import subprocess
from pathlib import Path

from blastradius.repo_contract_checks import run_repo_contract_checks


def _git_init_and_commit(repo: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_python_classmethod_kwonly_break_and_unrelated_0fp(tmp_path: Path) -> None:
    """Catch Class.from_model calls while staying silent on unrelated .from_model() calls."""
    repo = tmp_path / "py_cls_repo"
    _write(repo / "pkg/__init__.py", "from .models import PersonaSnapshot\n")
    _write(
        repo / "pkg/models.py",
        (
            "class Base:\n"
            "    pass\n\n"
            "class PersonaSnapshot(Base):\n"
            "    @classmethod\n"
            "    def from_model(cls, persona):\n"
            "        return cls()\n\n"
            "class FullPersonaSnapshot(PersonaSnapshot):\n"
            "    @classmethod\n"
            "    def from_model(cls, persona):\n"
            "        return cls()\n\n"
            "class DocumentSet:\n"
            "    @classmethod\n"
            "    def from_model(cls, ds):\n"
            "        return cls()\n"
        ),
    )
    _write(
        repo / "pkg/caller_a.py",
        (
            "from pkg.models import PersonaSnapshot, FullPersonaSnapshot, DocumentSet\n\n"
            "def load(p, ds, arbitrary):\n"
            "    a = PersonaSnapshot.from_model(p)\n"
            "    b = FullPersonaSnapshot.from_model(p)\n"
            "    c = DocumentSet.from_model(ds)\n"
            "    d = arbitrary.from_model(p)\n"
            "    return a, b, c, d\n"
        ),
    )
    _write(
        repo / "pkg/caller_b.py",
        (
            "from pkg import PersonaSnapshot as PS\n"
            "import pkg.models as mods\n\n"
            "def load_two(p):\n"
            "    return PS.from_model(p), mods.PersonaSnapshot.from_model(p)\n"
        ),
    )
    _git_init_and_commit(repo)

    _write(
        repo / "pkg/models.py",
        (
            "class Base:\n"
            "    pass\n\n"
            "class PersonaSnapshot(Base):\n"
            "    @classmethod\n"
            "    def from_model(cls, persona, *, stress_audit_flag: bool):\n"
            "        return cls()\n\n"
            "class FullPersonaSnapshot(PersonaSnapshot):\n"
            "    @classmethod\n"
            "    def from_model(cls, persona):\n"
            "        return cls()\n\n"
            "class DocumentSet:\n"
            "    @classmethod\n"
            "    def from_model(cls, ds):\n"
            "        return cls()\n"
        ),
    )
    res = run_repo_contract_checks(repo)
    assert res["overall_status"] == "confirmed_break"
    breaks = [f for f in res["findings"] if f["status"] == "confirmed_break"]
    sites = {(f["file"], f["line"]) for f in breaks}
    assert sites == {
        ("pkg/caller_a.py", 4),
        ("pkg/caller_b.py", 5),
    }
    assert len(breaks) == 3  # 1 in caller_a + 2 on line 5 in caller_b (PS + mods.PersonaSnapshot)

    # Repairing all 3 call sites drops confirmed_break to 0.
    _write(
        repo / "pkg/caller_a.py",
        (
            "from pkg.models import PersonaSnapshot, FullPersonaSnapshot, DocumentSet\n\n"
            "def load(p, ds, arbitrary):\n"
            "    a = PersonaSnapshot.from_model(p, stress_audit_flag=True)\n"
            "    b = FullPersonaSnapshot.from_model(p)\n"
            "    c = DocumentSet.from_model(ds)\n"
            "    d = arbitrary.from_model(p)\n"
            "    return a, b, c, d\n"
        ),
    )
    _write(
        repo / "pkg/caller_b.py",
        (
            "from pkg import PersonaSnapshot as PS\n"
            "import pkg.models as mods\n\n"
            "def load_two(p):\n"
            "    return (\n"
            "        PS.from_model(p, stress_audit_flag=True),\n"
            "        mods.PersonaSnapshot.from_model(p, stress_audit_flag=True),\n"
            "    )\n"
        ),
    )
    repaired = run_repo_contract_checks(repo)
    assert [f for f in repaired["findings"] if f["status"] == "confirmed_break"] == []


def test_python_staticmethod_instance_super_and_subclass_inheritance(tmp_path: Path) -> None:
    """Support @staticmethod (no self/cls strip), super().m(), and non-overriding subclasses."""
    repo = tmp_path / "py_sub_repo"
    _write(
        repo / "svc.py",
        (
            "class Service:\n"
            "    @staticmethod\n"
            "    def compute(a, b):\n"
            "        return a + b\n\n"
            "    def run(self, x):\n"
            "        return x\n"
        ),
    )
    _write(
        repo / "sub.py",
        (
            "from svc import Service\n\n"
            "class Child(Service):\n"
            "    def helper(self, x):\n"
            "        return super().run(x)\n\n"
            "def call_sites(s):\n"
            "    return Child.compute(1, 2), s.compute(1, 2)\n"
        ),
    )
    _git_init_and_commit(repo)

    _write(
        repo / "svc.py",
        (
            "class Service:\n"
            "    @staticmethod\n"
            "    def compute(a, b, c):\n"
            "        return a + b + c\n\n"
            "    def run(self, x, mode):\n"
            "        return x\n"
        ),
    )
    res = run_repo_contract_checks(repo)
    assert res["overall_status"] == "confirmed_break"
    breaks = [f for f in res["findings"] if f["status"] == "confirmed_break"]
    sites = {(f["file"], f["line"]) for f in breaks}
    # super().run(x) + Child.compute(1, 2) caught; bare parameter s.compute(1, 2) stays 0 FP
    assert sites == {("sub.py", 5), ("sub.py", 8)}
