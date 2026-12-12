"""Static extraction of evidenced Python execution roots.

Purely static (no execution) discovery of the directories a Python file puts
on ``sys.path``, plus ``pyproject.toml`` pytest ``pythonpath`` and contained
``Dockerfile`` launch roots.
"""

from __future__ import annotations

import ast
import importlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import ModuleType

from blastradius.config_io import read_contained_config_bytes
from blastradius.extractors.models import SysPathMutation

try:
    tomllib: ModuleType | None = importlib.import_module("tomllib")
except ImportError:  # pragma: no cover - Python < 3.11
    tomllib = None

_SYS_PATH_MUTATION_KINDS: frozenset[str] = frozenset({"sys.path.insert", "sys.path.append"})


@dataclass(frozen=True)
class RootEvidence:
    """A single piece of static evidence for a Python execution root."""

    root_rel: str
    scope_dir: str
    kind: str
    source_file: str
    line: int
    priority: int
    test_only: bool = False


def _expr_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parts: list[str] = []
        cur: ast.expr = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            return ".".join(reversed(parts))
    return None


def _pdir(path: str) -> str:
    if path in ("", "."):
        return ".."
    if path == "..":
        return "../.."
    return str(PurePosixPath(path).parent) or ".."


def _eval_path_expr(node: ast.expr, file_posix: str) -> str | None:
    """Evaluate a path expression to a repo-relative POSIX path, or ``None``."""

    def _eval(expr: ast.expr) -> str | None:
        if isinstance(expr, ast.Name):
            return file_posix if expr.id == "__file__" else None
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        if isinstance(expr, ast.Call):
            if (
                isinstance(expr.func, ast.Attribute)
                and isinstance(expr.func.value, ast.Call)
                and not expr.keywords
                and not expr.args
            ):
                obj = _eval(expr.func.value)
                if obj is None:
                    return None
                if expr.func.attr == "resolve":
                    return obj
                return _pdir(obj) if expr.func.attr == "parent" else None
            func = _expr_name(expr.func)
            if func in ("Path", "os.path.abspath") and len(expr.args) == 1:
                return _eval(expr.args[0]) if _is_dunder_file(expr.args[0]) else None
            if func in ("os.path.dirname", "os.path.normpath", "str") and len(expr.args) == 1:
                inner = _eval(expr.args[0])
                if inner is None:
                    return None
                if func == "os.path.dirname":
                    return _pdir(inner)
                return str(PurePosixPath(inner)) if func == "os.path.normpath" else inner
            if func == "os.path.join" and expr.args:
                parts = [_eval(arg) for arg in expr.args]
                return None if any(p is None for p in parts) else str(
                    PurePosixPath(*(p for p in parts if p is not None))
                )
            return None
        if isinstance(expr, ast.Attribute):
            value = _eval(expr.value)
            if value is None:
                return None
            if expr.attr == "resolve":
                return value
            return _pdir(value) if expr.attr == "parent" else None
        if (
            isinstance(expr, ast.BinOp)
            and isinstance(expr.op, ast.Add)
            and isinstance(expr.right, ast.Constant)
            and isinstance(expr.right.value, str)
        ):
            left = _eval(expr.left)
            return str(PurePosixPath(left, expr.right.value)) if left is not None else None
        return None

    return _eval(node)


def _is_dunder_file(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and node.id == "__file__"


def _sys_path_mutations(tree: ast.Module) -> Iterator[tuple[str, ast.expr, int, ast.expr | None]]:
    """Yield ``(kind, expr_node, line, index)`` for unconditional top-level mutations."""
    for node in tree.body:
        call = (
            node.value
            if isinstance(node, ast.Expr)
            else (node.value if isinstance(node, (ast.Assign, ast.AnnAssign)) else None)
        )
        if not isinstance(call, ast.Call):
            continue
        func = _expr_name(call.func)
        if func == "sys.path.insert" and len(call.args) >= 2:
            yield ("sys.path.insert", call.args[1], call.lineno, call.args[0])
        elif func == "sys.path.append" and len(call.args) >= 1:
            yield ("sys.path.append", call.args[0], call.lineno, None)


def _resolve_contained_dir(
    repo_root: Path,
    raw_rel: str,
    dir_cache: dict[str, str | None] | None = None,
    root_resolved: Path | None = None,
) -> str | None:
    """Resolve ``raw_rel`` inside ``repo_root`` and return POSIX path or None if escaping."""
    if dir_cache is not None and raw_rel in dir_cache:
        return dir_cache[raw_rel]
    base_root = root_resolved if root_resolved is not None else repo_root.resolve()
    try:
        resolved = (base_root / raw_rel).resolve()
    except OSError:
        if dir_cache is not None:
            dir_cache[raw_rel] = None
        return None
    if not resolved.is_relative_to(base_root):
        if dir_cache is not None:
            dir_cache[raw_rel] = None
        return None
    result = resolved.relative_to(base_root).as_posix() or "."
    if dir_cache is not None:
        dir_cache[raw_rel] = result
    return result


def extract_sys_path_mutations(tree: ast.Module, posix_file: str) -> list[SysPathMutation]:
    """Extract top-level ``sys.path.insert`` / ``sys.path.append`` facts from an AST."""
    out: list[SysPathMutation] = []
    for kind, expr, line, index in _sys_path_mutations(tree):
        root = _eval_path_expr(expr, posix_file)
        if root is None:
            out.append(SysPathMutation(kind=kind, target_path="", line=line, evaluatable=False))
            continue
        insert_idx = (
            int(index.value)
            if kind == "sys.path.insert"
            and isinstance(index, ast.Constant)
            and isinstance(index.value, int)
            else None
        )
        out.append(
            SysPathMutation(
                kind=kind,
                target_path=str(PurePosixPath(root)),
                line=line,
                insert_index=insert_idx,
                evaluatable=True,
            )
        )
    return out


def resolve_sys_path_evidence(
    posix_file: str,
    mutations: Sequence[SysPathMutation],
    repo_root: Path,
    *,
    dir_cache: dict[str, str | None] | None = None,
    root_resolved: Path | None = None,
) -> tuple[tuple[RootEvidence, ...], tuple[str, ...], tuple[str, ...]]:
    """Resolve pre-extracted ``sys.path`` mutations against ``repo_root`` containment."""
    if not mutations:
        return (), (), ()
    scope_dir = str(PurePosixPath(posix_file).parent)
    evidences: list[RootEvidence] = []
    warnings: list[str] = []
    order: list[str] = []

    for mut in mutations:
        if not mut.evaluatable:
            warnings.append(
                f"{posix_file}:{mut.line}: cannot statically evaluate {mut.kind} argument; "
                "ignoring sys.path mutation"
            )
            continue
        root_rel = _resolve_contained_dir(
            repo_root, mut.target_path, dir_cache=dir_cache, root_resolved=root_resolved
        )
        if root_rel is None:
            warnings.append(
                f"{posix_file}:{mut.line}: {mut.kind} target {mut.target_path} "
                "escapes repo_root; ignoring"
            )
            continue
        evidence = RootEvidence(root_rel, scope_dir, mut.kind, posix_file, mut.line, 0)
        if mut.kind == "sys.path.insert":
            idx = 0 if mut.insert_index is None else max(0, min(mut.insert_index, len(order)))
            order.insert(idx, root_rel)
        else:
            order.append(root_rel)
        evidences.append(evidence)

    ordered_roots = tuple(dict.fromkeys(order))
    by_root = {root: len(ordered_roots) - i for i, root in enumerate(ordered_roots)}
    final_evidences = sorted(
        (
            RootEvidence(
                e.root_rel, e.scope_dir, e.kind, e.source_file, e.line,
                by_root.get(e.root_rel, 0), e.test_only,
            )
            for e in evidences
        ),
        key=lambda e: (-e.priority, e.source_file, e.line),
    )
    return tuple(final_evidences), ordered_roots, tuple(warnings)


def _discover_sys_path_evidence(
    posix_file: str, source: str, repo_root: Path
) -> tuple[tuple[RootEvidence, ...], tuple[str, ...], tuple[str, ...]]:
    """Discover ``sys.path`` mutation evidence for one Python file."""
    try:
        tree = ast.parse(source, filename=posix_file)
    except SyntaxError:
        return (), (), ()
    return resolve_sys_path_evidence(
        posix_file, extract_sys_path_mutations(tree, posix_file), repo_root
    )


def _parse_pythonpath_py310(text: str) -> object:
    """Minimal fallback parser for [tool.pytest.ini_options].pythonpath on Python 3.10."""
    import ast as _ast

    in_section = False
    pending: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if pending:
            pending.append(line)
            rhs = "\n".join(pending)
            if rhs.count("[") > rhs.count("]"):
                continue
            try:
                return _ast.literal_eval(rhs)
            except (SyntaxError, ValueError):
                return None
        if line.startswith("["):
            in_section = line == "[tool.pytest.ini_options]"
            continue
        if in_section and line.startswith("pythonpath") and "=" in line:
            rhs = line.split("=", 1)[1].strip()
            if rhs.count("[") > rhs.count("]"):
                pending = [rhs]
                continue
            try:
                return _ast.literal_eval(rhs)
            except (SyntaxError, ValueError):
                return None
    return None


def _discover_pyproject_roots(
    repo_root: Path,
) -> tuple[tuple[RootEvidence, ...], tuple[str, ...], tuple[str, ...]]:
    """Read ``[tool.pytest.ini_options].pythonpath`` from ``pyproject.toml``."""
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return (), (), ()
    data_bytes, reason = read_contained_config_bytes(repo_root, pyproject)
    if reason is not None or data_bytes is None:
        return (), (), ()
    try:
        text = data_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return (), (), ()
    raw: object = None
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return (), (), ()
        ini = data.get("tool", {}).get("pytest", {}).get("ini_options", {})
        if not isinstance(data, dict) or not isinstance(ini, dict):
            return (), (), ()
        raw = ini.get("pythonpath")
    else:
        raw = _parse_pythonpath_py310(text)
    if raw is None:
        return (), (), ()
    warnings: list[str] = []
    if isinstance(raw, str):
        entries = [raw]
    elif isinstance(raw, list):
        entries = [e for e in raw if isinstance(e, str)]
        if len(entries) != len(raw):
            warnings.append(
                "pyproject.toml: [tool.pytest.ini_options] pythonpath contains "
                "non-string entries; ignoring invalid entries"
            )
    else:
        warnings.append(
            "pyproject.toml: [tool.pytest.ini_options] pythonpath must be a "
            "string or list of strings; ignoring"
        )
        return (), (), tuple(warnings)
    if not entries:
        return (), (), tuple(warnings)
    evidences: list[RootEvidence] = []
    roots: list[str] = []
    for entry in entries:
        root = str(PurePosixPath(entry.replace("\\", "/"))) or "."
        root_rel = _resolve_contained_dir(repo_root, root)
        if root_rel is None:
            continue
        evidences.append(
            RootEvidence(root_rel, ".", "pytest-pythonpath", "pyproject.toml", 0, 0, True)
        )
        roots.append(root_rel)
    return tuple(evidences), tuple(roots), tuple(warnings)


def _discover_dockerfile_roots(
    repo_root: Path,
) -> tuple[tuple[RootEvidence, ...], tuple[str, ...], tuple[str, ...]]:
    """Optionally corroborate an app root from a ``Dockerfile`` WORKDIR."""
    dockerfile = repo_root / "Dockerfile"
    if not dockerfile.is_file():
        return (), (), ()
    data_bytes, reason = read_contained_config_bytes(repo_root, dockerfile)
    if reason is not None or data_bytes is None:
        return (), (), ()
    try:
        lines = data_bytes.decode("utf-8-sig").splitlines()
    except UnicodeDecodeError:
        return (), (), ()
    evidences: list[RootEvidence] = []
    roots: list[str] = []
    for line_no, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or not stripped.upper().startswith("WORKDIR "):
            continue
        raw_dir = stripped[len("WORKDIR "):].strip().strip('"')
        target = raw_dir.replace("\\", "/").lstrip("/") or "."
        root_rel = _resolve_contained_dir(repo_root, target)
        if root_rel is None or not (repo_root / root_rel).is_dir():
            continue
        evidences.append(RootEvidence(root_rel, ".", "dockerfile", "Dockerfile", line_no, 0))
        roots.append(root_rel)
    return tuple(evidences), tuple(roots), ()
