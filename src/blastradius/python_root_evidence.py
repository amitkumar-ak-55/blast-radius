"""Static extraction of evidenced Python execution roots.

Purely static (no execution) discovery of the directories a Python file puts
on ``sys.path``, plus ``pyproject.toml`` pytest ``pythonpath`` and contained
``Dockerfile`` launch roots.
"""

from __future__ import annotations

import ast
import importlib
from collections.abc import Collection, Iterator, Sequence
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


_SKIP_DIRS: frozenset[str] = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env",
    "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".blastradius", "dist", "build",
})


def _iter_contained_files(
    repo_root: Path,
    exact_names: frozenset[str],
    prefixes: tuple[str, ...] = (),
    *,
    known_files: Collection[str] | None = None,
) -> list[Path]:
    """Walk ``repo_root`` safely (no symlinks) for contained config files."""
    import os

    root_resolved = repo_root.resolve()
    found: list[Path] = []
    if known_files is not None:
        for rel in sorted(known_files):
            parts = rel.split("/")
            if any(seg in _SKIP_DIRS or seg.endswith(".egg-info") for seg in parts[:-1]):
                continue
            fname = parts[-1]
            if fname not in exact_names and not (prefixes and fname.startswith(prefixes)):
                continue
            fpath = root_resolved / rel
            try:
                if fpath.is_symlink() and not fpath.resolve().is_relative_to(root_resolved):
                    continue
                if fpath.is_file():
                    found.append(fpath)
            except OSError:
                continue
        return found
    for cur_dir, dirs, files in os.walk(root_resolved, followlinks=False):
        cur_p = Path(cur_dir)
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            if d in _SKIP_DIRS or d.endswith(".egg-info"):
                continue
            cand_d = cur_p / d
            if cand_d.is_symlink():
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs
        for fname in sorted(files):
            if fname not in exact_names and not (
                prefixes and fname.startswith(prefixes)
            ):
                continue
            fpath = cur_p / fname
            if fpath.is_symlink():
                try:
                    if not fpath.resolve().is_relative_to(root_resolved):
                        continue
                except OSError:
                    continue
            found.append(fpath)
    found.sort(key=lambda p: p.relative_to(root_resolved).as_posix())
    return found


def _has_py_package_project(data: dict[str, object]) -> bool:
    """Return True if parsed ``pyproject.toml`` declares a Python project/build root."""
    if any(k in data for k in ("project", "build-system")):
        return True
    tool = data.get("tool")
    if isinstance(tool, dict):
        return any(k in tool for k in ("poetry", "setuptools", "hatch", "pdm", "flit", "uv"))
    return False


def _discover_pyproject_roots(
    repo_root: Path,
    *,
    files: list[Path] | None = None,
) -> tuple[tuple[RootEvidence, ...], tuple[str, ...], tuple[str, ...]]:
    """Read ``pyproject.toml`` files for pytest ``pythonpath`` and nested project roots."""
    root_resolved = repo_root.resolve()
    pyprojects = (
        files
        if files is not None
        else _iter_contained_files(root_resolved, frozenset({"pyproject.toml"}))
    )
    if not pyprojects:
        return (), (), ()
    evidences: list[RootEvidence] = []
    roots: list[str] = []
    warnings: list[str] = []
    for pyproject in pyprojects:
        data_bytes, reason = read_contained_config_bytes(root_resolved, pyproject)
        if reason is not None or data_bytes is None:
            continue
        try:
            text = data_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            continue
        try:
            rel_pyproject = pyproject.relative_to(root_resolved).as_posix()
        except ValueError:
            continue
        scope_dir = pyproject.parent.relative_to(root_resolved).as_posix() or "."
        data_obj: dict[str, object] | None = None
        raw: object = None
        if tomllib is not None:
            try:
                loaded = tomllib.loads(text)
            except tomllib.TOMLDecodeError:
                continue
            if isinstance(loaded, dict):
                data_obj = loaded
                tool = loaded.get("tool")
                pytest_cfg = tool.get("pytest") if isinstance(tool, dict) else None
                ini = pytest_cfg.get("ini_options") if isinstance(pytest_cfg, dict) else None
                if isinstance(ini, dict):
                    raw = ini.get("pythonpath")
        else:
            raw = _parse_pythonpath_py310(text)

        if scope_dir != "." and not (pyproject.parent / "__init__.py").exists():
            is_py_proj = (
                _has_py_package_project(data_obj)
                if data_obj is not None
                else ("[project]" in text or "[build-system]" in text or "[tool.poetry]" in text)
            )
            if is_py_proj:
                evidences.append(
                    RootEvidence(
                        scope_dir, scope_dir, "pyproject-root", rel_pyproject, 0, 0, False
                    )
                )
                roots.append(scope_dir)
                src_dir = pyproject.parent / "src"
                if src_dir.is_dir() and not (src_dir / "__init__.py").exists():
                    src_rel = f"{scope_dir}/src"
                    evidences.append(
                        RootEvidence(
                            src_rel, scope_dir, "pyproject-src", rel_pyproject, 0, 0, False
                        )
                    )
                    roots.append(src_rel)

        if raw is None:
            continue
        if isinstance(raw, str):
            entries = [raw]
        elif isinstance(raw, list):
            entries = [e for e in raw if isinstance(e, str)]
            if len(entries) != len(raw):
                warnings.append(
                    f"{rel_pyproject}: [tool.pytest.ini_options] pythonpath contains "
                    "non-string entries; ignoring invalid entries"
                )
        else:
            warnings.append(
                f"{rel_pyproject}: [tool.pytest.ini_options] pythonpath must be a "
                "string or list of strings; ignoring"
            )
            continue
        for entry in entries:
            entry_norm = str(PurePosixPath(entry.replace("\\", "/"))) or "."
            base_sub = (
                entry_norm
                if scope_dir == "."
                else str(PurePosixPath(scope_dir, entry_norm))
            )
            root_rel = _resolve_contained_dir(root_resolved, base_sub)
            if root_rel is None:
                continue
            evidences.append(
                RootEvidence(root_rel, scope_dir, "pytest-pythonpath", rel_pyproject, 0, 0, True)
            )
            roots.append(root_rel)
    return tuple(evidences), tuple(roots), tuple(warnings)


def _discover_dockerfile_roots(
    repo_root: Path,
    *,
    files: list[Path] | None = None,
) -> tuple[tuple[RootEvidence, ...], tuple[str, ...], tuple[str, ...]]:
    """Optionally corroborate app roots from contained ``Dockerfile`` WORKDIRs."""
    root_resolved = repo_root.resolve()
    dockerfiles = (
        files
        if files is not None
        else _iter_contained_files(
            root_resolved, frozenset({"Dockerfile"}), prefixes=("Dockerfile.",)
        )
    )
    if not dockerfiles:
        return (), (), ()
    evidences: list[RootEvidence] = []
    roots: list[str] = []
    for dockerfile in dockerfiles:
        data_bytes, reason = read_contained_config_bytes(root_resolved, dockerfile)
        if reason is not None or data_bytes is None:
            continue
        try:
            lines = data_bytes.decode("utf-8-sig").splitlines()
            rel_df = dockerfile.relative_to(root_resolved).as_posix()
        except (UnicodeDecodeError, ValueError):
            continue
        scope_dir = dockerfile.parent.relative_to(root_resolved).as_posix() or "."
        for line_no, raw in enumerate(lines, start=1):
            stripped = raw.strip()
            if (
                not stripped
                or stripped.startswith("#")
                or not stripped.upper().startswith("WORKDIR ")
            ):
                continue
            raw_dir = stripped[len("WORKDIR "):].strip().strip('"')
            target = raw_dir.replace("\\", "/").lstrip("/") or "."
            if scope_dir == ".":
                root_rel = _resolve_contained_dir(root_resolved, target)
            else:
                scoped_target = (
                    str(PurePosixPath(scope_dir, target)) if target != "." else scope_dir
                )
                root_rel = _resolve_contained_dir(root_resolved, scoped_target)
                if root_rel is None or not (root_resolved / root_rel).is_dir():
                    root_rel = _resolve_contained_dir(root_resolved, scope_dir)
            if root_rel is None or not (root_resolved / root_rel).is_dir():
                continue
            evidences.append(RootEvidence(root_rel, scope_dir, "dockerfile", rel_df, line_no, 0))
            roots.append(root_rel)
    return tuple(evidences), tuple(roots), ()
