"""Unit tests for indexer.py and resolver.py edge cases."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from blastradius.graph import build_graph
from blastradius.indexer import index_repo, iter_python_files, parse_file
from blastradius.resolver import resolve_references


def test_skips_ignored_dirs_and_respects_gitignore(tmp_path: Path) -> None:
    """Indexer skips standard junk dirs and .gitignore rules."""
    (tmp_path / ".gitignore").write_text("ignored_dir/\n*_gen.py\n!keep_gen.py\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("def ok() -> None:\n    pass\n", encoding="utf-8")
    (tmp_path / "foo_gen.py").write_text("def skip() -> None:\n    pass\n", encoding="utf-8")
    (tmp_path / "keep_gen.py").write_text("def keep() -> None:\n    pass\n", encoding="utf-8")

    for skip in [".venv", "venv", "node_modules", "__pycache__", ".git", ".blastradius", "pkg.egg-info", "ignored_dir"]:
        d = tmp_path / skip
        d.mkdir(parents=True)
        (d / "noise.py").write_text("def bad() -> None:\n    pass\n", encoding="utf-8")

    files = [p.relative_to(tmp_path).as_posix() for p in iter_python_files(tmp_path)]
    assert files == ["keep_gen.py", "main.py"]


def test_handles_syntax_error_and_non_utf8_without_crashing(tmp_path: Path) -> None:
    """Broken syntax, invalid UTF-8, and NUL bytes produce warnings and keep indexing."""
    (tmp_path / "good.py").write_text("def alive() -> int:\n    return 1\n", encoding="utf-8")
    (tmp_path / "broken_syntax.py").write_text("def oops(:\n    pass\n", encoding="utf-8")
    (tmp_path / "bad_encoding.py").write_bytes(b"x = '\xff\xfe\xfd'\n")
    (tmp_path / "binary_like.py").write_bytes(b"def f(): pass\x00\x01\x02")

    facts = index_repo(tmp_path)
    assert set(facts.keys()) == {"bad_encoding.py", "binary_like.py", "broken_syntax.py", "good.py"}
    assert len(facts["good.py"].definitions) == 1
    assert any("syntax error" in w for w in facts["broken_syntax.py"].warnings)
    assert any("non-UTF-8" in w for w in facts["bad_encoding.py"].warnings)
    assert any("binary" in w for w in facts["binary_like.py"].warnings)


def test_nested_function_is_function_not_method(tmp_path: Path) -> None:
    """Nested functions inside functions must have kind='function', not 'method'."""
    f = tmp_path / "mod.py"
    f.write_text(
        "def outer() -> None:\n"
        "    def inner() -> None:\n"
        "        pass\n"
        "class Box:\n"
        "    def open(self) -> None:\n"
        "        def helper() -> None:\n"
        "            pass\n",
        encoding="utf-8",
    )
    facts = parse_file(f, tmp_path)
    kinds = {d.name: d.kind for d in facts.definitions}
    assert kinds == {
        "outer": "function",
        "inner": "function",
        "Box": "class",
        "open": "method",
        "helper": "function",
    }


def test_self_inheritance_and_unannotated_name_match_only(tmp_path: Path) -> None:
    """self.method() resolves direct/inherited; unannotated obj.method() stays name-match-only."""
    (tmp_path / "base.py").write_text(
        "class BaseService:\n"
        "    def audit(self) -> None:\n"
        "        pass\n",
        encoding="utf-8",
    )
    (tmp_path / "service.py").write_text(
        "from base import BaseService\n\n"
        "class UserService(BaseService):\n"
        "    def run(self) -> None:\n"
        "        self.audit()\n"
        "        self.local_step()\n\n"
        "    def local_step(self) -> None:\n"
        "        pass\n",
        encoding="utf-8",
    )
    (tmp_path / "caller.py").write_text(
        "def trigger(unknown_obj) -> None:\n"
        "    unknown_obj.local_step()\n",
        encoding="utf-8",
    )

    facts = index_repo(tmp_path)
    graph = build_graph(resolve_references(facts, tmp_path), facts)

    audit_callers = graph.get_callers("base.BaseService.audit")
    assert len(audit_callers) == 1
    assert audit_callers[0].enclosing_function == "UserService.run"
    assert audit_callers[0].confidence == "via-import"

    step_callers = graph.get_callers("service.UserService.local_step")
    by_file = {c.file: c.confidence for c in step_callers}
    assert by_file == {
        "service.py": "direct",
        "caller.py": "name-match-only",
    }


def test_init_reexport_chain_and_string_patch_ref(tmp_path: Path) -> None:
    """Multi-hop __init__.py re-exports resolve direct; mock.patch strings are name-match-only."""
    pkg = tmp_path / "pkg"
    sub = pkg / "sub"
    sub.mkdir(parents=True)
    (pkg / "__init__.py").write_text("from .sub import compute\n", encoding="utf-8")
    (sub / "__init__.py").write_text("from .impl import compute\n", encoding="utf-8")
    (sub / "impl.py").write_text("def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (tmp_path / "app.py").write_text(
        "from pkg import compute\n\ndef run() -> int:\n    return compute(2)\n",
        encoding="utf-8",
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_app.py").write_text(
        'from unittest.mock import patch\n\n'
        'def test_patch() -> None:\n'
        '    with patch("pkg.sub.impl.compute"):\n'
        '        pass\n',
        encoding="utf-8",
    )

    facts = index_repo(tmp_path)
    graph = build_graph(resolve_references(facts, tmp_path), facts)
    callers = graph.get_callers("pkg.sub.impl.compute")
    assert [(c.file, c.confidence) for c in callers] == [
        ("app.py", "direct"),
        ("tests/test_app.py", "name-match-only"),
    ]


def test_symlink_loop_does_not_hang(tmp_path: Path) -> None:
    """Symlink pointing back to parent directory must not cause infinite recursion."""
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "a.py").write_text("def ping() -> None:\n    pass\n", encoding="utf-8")
    loop = sub / "loop"
    try:
        os.symlink(tmp_path, loop, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted in this Windows environment")

    files = iter_python_files(tmp_path)
    assert [p.relative_to(tmp_path).as_posix() for p in files] == ["sub/a.py"]


def test_src_layout_star_reexport_overload_init_and_builtins(tmp_path: Path) -> None:
    """Verify src/ layout, * re-exports, @overload dedup, __init__ calls, and builtin filtering."""
    pkg = tmp_path / "src" / "mylib"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("from .core import *\n", encoding="utf-8")
    (pkg / "core.py").write_text(
        "from typing import overload\n\n"
        "@overload\n"
        "def open(path: str) -> str: ...\n"
        "@overload\n"
        "def open(path: bytes) -> bytes: ...\n"
        "def open(path: str | bytes) -> str | bytes:\n"
        "    return path\n\n"
        "class Client:\n"
        "    def __init__(self, host: str) -> None:\n"
        "        self.host = host\n",
        encoding="utf-8",
    )
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_mylib.py").write_text(
        "import mylib\n"
        "from mylib.core import Client\n\n"
        "def test_client() -> None:\n"
        "    c = Client('localhost')\n"
        "    mylib.open('x')\n"
        "    with open('file.txt'):\n"
        "        pass\n",
        encoding="utf-8",
    )

    facts = index_repo(tmp_path)
    # @overload stubs deduplicated when concrete implementation exists
    open_defs = [d for d in facts["src/mylib/core.py"].definitions if d.name == "open"]
    assert len(open_defs) == 1

    graph = build_graph(resolve_references(facts, tmp_path), facts)
    # mylib.open resolves directly; bare builtin open() does NOT produce false name-match-only
    open_callers = graph.get_callers("src.mylib.core.open")
    assert len(open_callers) == 1
    assert open_callers[0].confidence == "direct"
    assert open_callers[0].line == 6

    # Client(...) instantiation resolves directly to Client.__init__
    init_callers = graph.get_callers("src.mylib.core.Client.__init__")
    assert len(init_callers) == 1
    assert init_callers[0].file == "tests/test_mylib.py"
    assert init_callers[0].confidence == "direct"


def test_super_method_call_resolution(tmp_path: Path) -> None:
    """super().method() resolves directly to the parent class implementation."""
    (tmp_path / "base.py").write_text(
        "class Base:\n"
        "    def __init__(self, x: int) -> None:\n"
        "        self.x = x\n"
        "    def process(self) -> int:\n"
        "        return self.x\n",
        encoding="utf-8",
    )
    (tmp_path / "child.py").write_text(
        "from base import Base\n\n"
        "class Child(Base):\n"
        "    def __init__(self, x: int) -> None:\n"
        "        super().__init__(x)\n"
        "    def process(self) -> int:\n"
        "        return super().process() + 1\n",
        encoding="utf-8",
    )
    facts = index_repo(tmp_path)
    graph = build_graph(resolve_references(facts, tmp_path), facts)

    init_callers = graph.get_callers("base.Base.__init__")
    assert [(c.file, c.enclosing_function, c.confidence) for c in init_callers] == [
        ("child.py", "Child.__init__", "direct")
    ]
    proc_callers = graph.get_callers("base.Base.process")
    assert [(c.file, c.enclosing_function, c.confidence) for c in proc_callers] == [
        ("child.py", "Child.process", "direct")
    ]
