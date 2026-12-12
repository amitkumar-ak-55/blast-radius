"""Tests for Stage 4B (PR 2): Dataclass, TypedDict & NamedTuple precision."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from blastradius.cache import _CACHE_VERSION, deserialize_file_facts, serialize_file_facts
from blastradius.indexer import parse_python_source
from blastradius.server import (
    _graph_cache,
    ensure_graph_state,
    run_get_blast_radius,
    run_get_symbol_context,
)
from blastradius.verify_checks import _classify_ast_diff


def _write(repo: Path, rel: str, content: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content.encode("utf-8"))


def _fresh(repo: Path) -> None:
    _graph_cache.clear()
    (repo / ".blastradius").mkdir(parents=True, exist_ok=True)


def test_additive_dataclass_prunes_passive_imports_and_type_refs(tmp_path: Path) -> None:
    repo = tmp_path / "hub_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='hub'\n")
    _write(
        repo,
        "schema.py",
        "from dataclasses import dataclass, field\n\n"
        "@dataclass\n"
        "class FileFacts:\n"
        "    file: str\n"
        "    calls: list[str] = field(default_factory=list)\n",
    )
    _write(
        repo,
        "serializer.py",
        "from dataclasses import asdict\n"
        "from schema import FileFacts\n\n"
        "def load(name: str) -> FileFacts:\n"
        "    return FileFacts(file=name)\n\n"
        "def dump(facts: FileFacts) -> dict:\n"
        "    return asdict(facts)\n",
    )
    _write(
        repo,
        "subclass.py",
        "from dataclasses import dataclass\n"
        "from schema import FileFacts\n\n"
        "@dataclass\n"
        "class ExtendedFacts(FileFacts):\n"
        "    extra: int = 0\n",
    )
    _write(
        repo,
        "viewer_a.py",
        "from schema import FileFacts\n\n"
        "def render_a(facts: FileFacts) -> str:\n"
        "    return facts.file\n",
    )
    _write(
        repo,
        "viewer_b.py",
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from schema import FileFacts\n\n"
        "def render_b(facts: 'FileFacts') -> str:\n"
        "    return facts.file\n",
    )
    _write(
        repo,
        "indirect.py",
        "from serializer import load\n\n"
        "def run_load() -> object:\n"
        '    return load("a.py")\n',
    )
    _fresh(repo)

    additive = run_get_blast_radius(
        "schema.py",
        4,
        repo_path=str(repo),
        change_type="schema_or_dto",
        mutation_kind="additive_compatible",
    )
    assert "error" not in additive, additive
    add_files = {a["file"] for a in additive["affected"]}
    assert "serializer.py" in add_files
    assert "subclass.py" in add_files
    assert "viewer_a.py" not in add_files
    assert "viewer_b.py" not in add_files
    assert "indirect.py" not in add_files

    # Breaking changes retain full traversal recall.
    breaking = run_get_blast_radius(
        "schema.py",
        4,
        repo_path=str(repo),
        change_type="schema_or_dto",
        mutation_kind="breaking_change",
    )
    brk_files = {a["file"] for a in breaking["affected"]}
    assert {"serializer.py", "subclass.py", "viewer_a.py", "indirect.py"} <= brk_files

    ctx = run_get_symbol_context("FileFacts", repo_path=str(repo))
    assert ctx["definitions"][0]["structured_kind"] == "dataclass"
    field_names = [f["name"] for f in ctx["definitions"][0]["structured_fields"]]
    assert field_names == ["file", "calls"]


def test_typeddict_namedtuple_and_ast_diff_classification() -> None:
    pre_src = (
        "from dataclasses import dataclass, field, KW_ONLY\n"
        "from typing import ClassVar, NamedTuple, NotRequired, TypedDict\n\n"
        "@dataclass\n"
        "class Config:\n"
        "    count: ClassVar[int] = 0\n"
        "    name: str\n"
        "    _: KW_ONLY\n"
        "    tags: list[str] = field(default_factory=list)\n\n"
        "class UserDict(TypedDict, total=True):\n"
        "    id: int\n"
        "    bio: NotRequired[str]\n\n"
        "class Point(NamedTuple):\n"
        "    x: int\n"
        "    y: int\n"
    )
    post_add_src = pre_src.replace(
        "    tags: list[str] = field(default_factory=list)\n",
        "    tags: list[str] = field(default_factory=list)\n    note: str = ''\n",
    )
    pre_facts = parse_python_source("mod.py", pre_src, pre_src.splitlines())
    post_add_facts = parse_python_source("mod.py", post_add_src, post_add_src.splitlines())
    assert _classify_ast_diff(pre_facts, post_add_facts) == "dataclass_schema_additive"

    # Flipping frozen=True is breaking.
    post_frozen = pre_src.replace("@dataclass\n", "@dataclass(frozen=True)\n")
    assert _classify_ast_diff(
        pre_facts, parse_python_source("mod.py", post_frozen, post_frozen.splitlines())
    ) == "dataclass_schema_breaking"

    # Adding a field to NamedTuple breaks tuple unpacking.
    post_nt = pre_src + "    z: int = 0\n"
    assert _classify_ast_diff(
        pre_facts, parse_python_source("mod.py", post_nt, post_nt.splitlines())
    ) == "dataclass_schema_breaking"


def test_cache_roundtrip_v9_structured_types(tmp_path: Path) -> None:
    repo = tmp_path / "cache_v9"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='v9'\n")
    _write(
        repo,
        "types_mod.py",
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Item:\n"
        "    id: int\n"
        "    label: str = 'x'\n",
    )
    _fresh(repo)
    graph, _, _ = ensure_graph_state(repo)
    from blastradius.cache_codec import CACHE_MAGIC, decode_binary_payload

    raw_bytes = (repo / ".blastradius" / "cache.bin").read_bytes()
    raw = decode_binary_payload(raw_bytes, CACHE_MAGIC, _CACHE_VERSION)
    assert raw is not None
    assert _CACHE_VERSION == 12
    facts = graph._file_facts["types_mod.py"]
    roundtrip = deserialize_file_facts(serialize_file_facts(facts))
    assert roundtrip.structured_types == facts.structured_types
    assert roundtrip.structured_usages == facts.structured_usages


def test_typeddict_total_false_required_extraction() -> None:
    pre_src = (
        "from typing import TypedDict, Required\n\n"
        "class Config(TypedDict, total=False):\n"
        "    a: str\n"
        "    b: Required[int]\n"
    )
    post_add_src = pre_src + "    c: str\n"
    post_req_src = pre_src + "    d: Required[str]\n"
    pre_facts = parse_python_source("mod.py", pre_src, pre_src.splitlines())
    td = {m.type_symbol: m for m in pre_facts.structured_types}
    cfg = td["mod.Config"]
    assert cfg.kind == "typed_dict"
    assert cfg.total is False
    fields = {f.name: f for f in cfg.fields}
    assert fields["a"].required is False
    assert fields["a"].has_default is True
    assert fields["b"].required is True
    assert fields["b"].has_default is False

    # Adding an optional field to total=False TypedDict is additive.
    post_add = parse_python_source("mod.py", post_add_src, post_add_src.splitlines())
    assert _classify_ast_diff(pre_facts, post_add) == "dataclass_schema_additive"

    # Adding a Required field to total=False TypedDict is breaking.
    post_req = parse_python_source("mod.py", post_req_src, post_req_src.splitlines())
    assert _classify_ast_diff(pre_facts, post_req) == "dataclass_schema_breaking"


def test_42bf481693_filefacts_classifies_as_dataclass_schema_additive() -> None:
    git_bin = shutil.which("git")
    if git_bin is None:
        pytest.skip("git binary not found")
    repo_root = Path(__file__).resolve().parent.parent
    target = "src/blastradius/indexer.py"
    try:
        pre_proc = subprocess.run(
            [git_bin, "-C", str(repo_root), "show", "42bf481693^:" + target],
            capture_output=True,
            check=True,
            timeout=20,
        )
        post_proc = subprocess.run(
            [git_bin, "-C", str(repo_root), "show", "42bf481693:" + target],
            capture_output=True,
            check=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        pytest.skip("commit 42bf481693 not available in this repository")

    def _lines(raw: bytes) -> list[str]:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        return text.splitlines()

    pre_text = pre_proc.stdout.decode("utf-8-sig")
    post_text = post_proc.stdout.decode("utf-8-sig")
    pre_facts = parse_python_source(target, pre_text, _lines(pre_proc.stdout))
    post_facts = parse_python_source(target, post_text, _lines(post_proc.stdout))
    ff_def = next(d for d in pre_facts.definitions if d.name == "FileFacts")
    assert (
        _classify_ast_diff(pre_facts, post_facts, target_lines=[ff_def.line_start])
        == "dataclass_schema_additive"
    )


def test_classify_ast_diff_multi_class_does_not_mask_breaking_edit() -> None:
    pre_src = (
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Alpha:\n"
        "    a: int\n\n"
        "@dataclass\n"
        "class Beta:\n"
        "    b: str\n"
    )
    post_src = (
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Alpha:\n"
        "    a: int\n"
        "    extra: int = 0\n\n"
        "@dataclass\n"
        "class Beta:\n"
        "    b: int\n"
    )
    pre_facts = parse_python_source("multi.py", pre_src, pre_src.splitlines())
    post_facts = parse_python_source("multi.py", post_src, post_src.splitlines())
    assert _classify_ast_diff(pre_facts, post_facts) == "dataclass_schema_breaking"


def test_inherited_typeddict_and_dataclass_fields_merged(tmp_path: Path) -> None:
    repo = tmp_path / "inheritance_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='inherit'\n")
    _write(
        repo,
        "base.py",
        "from dataclasses import dataclass\n"
        "from typing import TypedDict\n\n"
        "class BaseTD(TypedDict):\n"
        "    id: int\n\n"
        "@dataclass\n"
        "class BaseDC:\n"
        "    id: int\n",
    )
    _write(
        repo,
        "child.py",
        "from dataclasses import dataclass\n"
        "from base import BaseDC, BaseTD\n\n"
        "class ChildTD(BaseTD):\n"
        "    id: str\n"
        "    name: str\n\n"
        "@dataclass\n"
        "class ChildDC(BaseDC):\n"
        "    id: str\n"
        "    name: str\n",
    )
    _fresh(repo)
    facts = ensure_graph_state(repo)[0]._file_facts["child.py"]
    by_symbol = {st.type_symbol: st for st in facts.structured_types}
    assert by_symbol["child.ChildTD"].kind == "typed_dict"

    td_ctx = run_get_symbol_context("ChildTD", repo_path=str(repo))
    td_fields = {
        f["name"]: f["annotation"] for f in td_ctx["definitions"][0]["structured_fields"]
    }
    assert td_fields == {"id": "str", "name": "str"}

    dc_ctx = run_get_symbol_context("ChildDC", repo_path=str(repo))
    dc_fields = {
        f["name"]: f["annotation"] for f in dc_ctx["definitions"][0]["structured_fields"]
    }
    assert dc_fields == {"id": "str", "name": "str"}


def test_base_replacement_and_inherited_field_change_are_breaking() -> None:
    pre_src = (
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Base:\n"
        "    id: int\n\n"
        "@dataclass\n"
        "class Child(Base):\n"
        "    name: str\n"
    )
    pre_facts = parse_python_source("mod.py", pre_src, pre_src.splitlines())
    child_line = next(d.line_start for d in pre_facts.definitions if d.name == "Child")

    base_type_src = pre_src.replace("class Base:\n    id: int", "class Base:\n    id: str")
    assert (
        _classify_ast_diff(
            pre_facts,
            parse_python_source("mod.py", base_type_src, base_type_src.splitlines()),
            target_lines=[child_line],
        )
        == "dataclass_schema_breaking"
    )

    base_replace_src = pre_src.replace(
        "@dataclass\nclass Child(Base):",
        "@dataclass\nclass Other:\n    id: int\n\n@dataclass\nclass Child(Other):",
    )
    assert (
        _classify_ast_diff(
            pre_facts,
            parse_python_source("mod.py", base_replace_src, base_replace_src.splitlines()),
            target_lines=[child_line],
        )
        == "dataclass_schema_breaking"
    )


def test_typeddict_dict_spread_kept_under_additive_pruning(tmp_path: Path) -> None:
    repo = tmp_path / "td_spread_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='tdspread'\n")
    _write(
        repo,
        "types_td.py",
        "from typing import NotRequired, TypedDict\n\n"
        "class Cfg(TypedDict, total=True):\n"
        "    host: str\n"
        "    port: NotRequired[int]\n",
    )
    _write(
        repo,
        "spread_user.py",
        "from types_td import Cfg\n\n"
        "def clone_cfg(cfg: Cfg) -> dict:\n"
        "    return {**cfg, 'extra': True}\n",
    )
    _write(
        repo,
        "reader_only.py",
        "from types_td import Cfg\n\n"
        "def read_host(cfg: Cfg) -> str:\n"
        "    return cfg['host']\n",
    )
    _fresh(repo)
    res = run_get_blast_radius(
        "types_td.py",
        3,
        repo_path=str(repo),
        change_type="schema_or_dto",
        mutation_kind="additive_compatible",
    )
    aff_files = {a["file"] for a in res["affected"]}
    assert "spread_user.py" in aff_files
    assert "reader_only.py" not in aff_files


def test_additive_pruning_preserves_mapped_test_files(tmp_path: Path) -> None:
    repo = tmp_path / "td_test_recall_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='tdrecall'\n")
    _write(
        repo,
        "models.py",
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Item:\n"
        "    id: int\n"
        "    note: str = ''\n",
    )
    _write(
        repo,
        "reader.py",
        "from models import Item\n\n"
        "def format_item(item: Item) -> str:\n"
        "    return f'{item.id}'\n",
    )
    _write(
        repo,
        "tests/test_reader.py",
        "from reader import format_item\n\n"
        "def test_format() -> None:\n"
        "    assert format_item is not None\n",
    )
    _fresh(repo)
    res = run_get_blast_radius(
        "models.py",
        4,
        repo_path=str(repo),
        change_type="schema_or_dto",
        mutation_kind="additive_compatible",
    )
    assert "reader.py" not in {a["file"] for a in res["affected"]}
    assert "tests/test_reader.py" in {tf["file"] for tf in res["test_files"]}
