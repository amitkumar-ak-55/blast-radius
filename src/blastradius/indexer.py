"""AST-based file walker and parser for Python repositories."""

from __future__ import annotations

import ast
import gc
import fnmatch
import os
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from blastradius.extractors.models import (
    AttrAccessRef,
    BlindSpot,
    ComponentPropSpec,
    DbTableDef,
    DbTableRef,
    DependsRef,
    FactoryReturn,
    HttpClientCall,
    HttpClientDef,
    JsxPropRef,
    MockRef,
    MountHelperCall,
    MountHelperDef,
    NextRewrite,
    PydanticModelInfo,
    RouteDeclaration,
    RouterInit,
    RouterMount,
    ServerActionDef,
    ServerActionRef,
    StructuredTypeInfo,
    StructuredTypeUsage,
    SysPathMutation,
)

PYTHON_EXTENSIONS: tuple[str, ...] = (".py",)
TS_EXTENSIONS: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx")
PRISMA_EXTENSIONS: tuple[str, ...] = (".prisma",)
SUPPORTED_EXTENSIONS: tuple[str, ...] = PYTHON_EXTENSIONS + TS_EXTENSIONS + PRISMA_EXTENSIONS

# Directories to always skip during indexing.
SKIP_DIRS: frozenset[str] = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env",
    "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".blastradius", "dist", "build",
})

_SKIP_SUFFIXES: tuple[str, ...] = (".egg-info",)
MAX_FILE_BYTES: int = 1024 * 1024  # 1 MB cap for generated files
_BINARY_CHECK_BYTES: int = 8192  # Inspect first 8 KB for NUL bytes


@dataclass
class Definition:
    """A function, class, or method definition extracted from AST."""

    name: str
    qualified_name: str
    file: str
    line_start: int
    line_end: int
    kind: str  # "function" | "class" | "method"
    signature: str
    docstring: str
    decorators: list[str] = field(default_factory=list)
    base_classes: list[str] = field(default_factory=list)
    parameter_annotations: dict[str, str] = field(default_factory=dict)
    return_annotation: str = ""


@dataclass
class ImportInfo:
    """An import statement extracted from AST."""

    module: str
    names: list[tuple[str, str | None]]
    file: str
    line: int
    is_from: bool


@dataclass
class CallSite:
    """A function/method call or decorator usage extracted from AST."""

    raw_name: str
    file: str
    line: int
    enclosing_function: str  # scope stack joined with '.', or "" for module-level
    snippet: str = ""
    receiver_type: str = ""  # statically known local type for receiver if any
    locally_shadowed: bool = False  # name is bound by a parameter or local assignment


@dataclass
class TypeRef:
    """A type-annotation or class reference extracted from AST."""

    raw_name: str
    file: str
    line: int
    enclosing_function: str
    snippet: str = ""


@dataclass
class Assignment:
    """A module-level assignment for re-export detection."""

    name: str
    file: str
    line: int
    value_source: str


@dataclass
class EnvKeyRef:
    """An environment or config key read/write extracted from AST."""

    key: str
    file: str
    line: int
    enclosing_function: str
    access_kind: str  # "read" | "write"
    snippet: str = ""


@dataclass
class StateAccess:
    """An in-function read/mutation of module-level state."""

    symbol_name: str
    file: str
    line: int
    enclosing_function: str
    access_kind: str  # "global_stmt" | "mutated_global"
    snippet: str = ""


@dataclass
class ContractEndpoint:
    """An HTTP/RPC route handler or outbound client endpoint reference."""

    protocol: str  # "http" | "rpc"
    role: str  # "server" | "client"
    method: str  # "GET" | "POST" | "PUT" | "PATCH" | "DELETE" | "ANY" | "RPC"
    path: str
    symbol: str
    file: str
    line: int


@dataclass
class FileFacts:
    """All facts extracted from a single source file."""

    file: str
    line_count: int = 0
    definitions: list[Definition] = field(default_factory=list)
    imports: list[ImportInfo] = field(default_factory=list)
    calls: list[CallSite] = field(default_factory=list)
    type_refs: list[TypeRef] = field(default_factory=list)
    assignments: list[Assignment] = field(default_factory=list)
    env_refs: list[EnvKeyRef] = field(default_factory=list)
    state_accesses: list[StateAccess] = field(default_factory=list)
    contract_endpoints: list[ContractEndpoint] = field(default_factory=list)
    string_refs: list[tuple[str, int, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    language: str = "python"
    exported_names: list[str] = field(default_factory=list)
    default_export: str = ""
    reexports: list[ImportInfo] = field(default_factory=list)
    parse_status: Literal["ok", "parse_error_stale"] = "ok"
    parse_error: str | None = None
    depends_refs: list[DependsRef] = field(default_factory=list)
    router_inits: list[RouterInit] = field(default_factory=list)
    router_mounts: list[RouterMount] = field(default_factory=list)
    mount_helpers: list[MountHelperDef] = field(default_factory=list)
    mount_helper_calls: list[MountHelperCall] = field(default_factory=list)
    route_declarations: list[RouteDeclaration] = field(default_factory=list)
    factory_returns: list[FactoryReturn] = field(default_factory=list)
    pydantic_models: list[PydanticModelInfo] = field(default_factory=list)
    attr_accesses: list[AttrAccessRef] = field(default_factory=list)
    db_table_defs: list[DbTableDef] = field(default_factory=list)
    db_table_refs: list[DbTableRef] = field(default_factory=list)
    structured_types: list[StructuredTypeInfo] = field(default_factory=list)
    structured_usages: list[StructuredTypeUsage] = field(default_factory=list)
    is_client_component: bool = False
    is_server_module: bool = False
    has_use_server: bool = False
    app_router_role: str = ""
    server_action_defs: list[ServerActionDef] = field(default_factory=list)
    server_action_refs: list[ServerActionRef] = field(default_factory=list)
    jsx_props: list[JsxPropRef] = field(default_factory=list)
    component_props: list[ComponentPropSpec] = field(default_factory=list)
    http_client_defs: list[HttpClientDef] = field(default_factory=list)
    http_client_calls: list[HttpClientCall] = field(default_factory=list)
    mock_refs: list[MockRef] = field(default_factory=list)
    next_rewrites: list[NextRewrite] = field(default_factory=list)
    blind_spots: list[BlindSpot] = field(default_factory=list)
    sys_path_mutations: list[SysPathMutation] = field(default_factory=list)


def posix_rel(path: Path, root: Path) -> str:
    """Return a POSIX-style relative path string."""
    return path.relative_to(root).as_posix()


def language_for_file(posix_file: str) -> str:
    """Return the logical language identifier for a source file."""
    if posix_file.endswith(PRISMA_EXTENSIONS):
        return "prisma"
    return "typescript" if posix_file.endswith(TS_EXTENSIONS) else "python"


@lru_cache(maxsize=32768)
def module_path_for_file(posix_file: str) -> str:
    """Convert a POSIX relative file path to a dotted module path."""
    if posix_file.endswith(".prisma"):
        p = posix_file[: -len(".prisma")]
        return p.replace("/", ".")
    if posix_file.endswith(".py"):
        p = posix_file.removesuffix(".py")
        if p.endswith("/__init__"):
            p = p[: -len("/__init__")]
        elif p == "__init__":
            return "__init__"
        return p.replace("/", ".")

    p = posix_file
    for ext in (".d.ts", *TS_EXTENSIONS):
        if p.endswith(ext):
            p = p[: -len(ext)]
            break
    if p.endswith("/index"):
        p = p[: -len("/index")]
    elif p == "index":
        return "index"
    return p.replace("/", ".")


def _matches_extensions(rel_or_name: str, extensions: tuple[str, ...]) -> bool:
    """Return True if path matches extensions or is a Next.js config file."""
    if rel_or_name.endswith(extensions):
        return True
    if extensions == SUPPORTED_EXTENSIONS:
        base = rel_or_name.rsplit("/", 1)[-1]
        if base in ("next.config.mjs", "next.config.cjs"):
            return True
    return False


def should_skip_dir(name: str) -> bool:
    """Return True if a directory name should always be ignored."""
    return name in SKIP_DIRS or any(name.endswith(s) for s in _SKIP_SUFFIXES)


def _load_gitignore_rules(repo_root: Path) -> list[tuple[str, bool, bool]]:
    """Parse root .gitignore into (pattern, negated, dir_only) tuples."""
    gitignore = repo_root / ".gitignore"
    if not gitignore.is_file():
        return []
    try:
        lines = gitignore.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        print(f"[blastradius] warning: cannot read .gitignore: {exc}", file=sys.stderr)
        return []

    rules: list[tuple[str, bool, bool]] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        if negated:
            line = line[1:].strip()
        if not line:
            continue
        dir_only = line.endswith("/")
        line = line.rstrip("/")
        if line:
            rules.append((line, negated, dir_only))
    return rules


def _is_gitignored(
    rel_posix: str,
    is_dir: bool,
    rules: list[tuple[str, bool, bool]],
) -> bool:
    """Check whether a relative POSIX path matches .gitignore rules."""
    if not rules:
        return False
    name = _pure_name(rel_posix)
    ignored = False
    for pattern, negated, dir_only in rules:
        anchored = pattern.startswith("/")
        clean = pattern.lstrip("/")
        if dir_only and not is_dir:
            parents = ["/".join(rel_posix.split("/")[:i])
                       for i in range(1, len(rel_posix.split("/")))]
            matched = any(_gitignore_match(parent, clean, anchored) for parent in parents)
        elif "/" in clean or anchored:
            matched = _gitignore_match(rel_posix, clean, anchored)
        else:
            matched = fnmatch.fnmatchcase(name, clean) or any(
                fnmatch.fnmatchcase(part, clean) for part in rel_posix.split("/")
            )
        if matched:
            ignored = not negated
    return ignored


def _gitignore_match(rel_posix: str, pattern: str, anchored: bool) -> bool:
    """Match a path pattern with single stars confined to one segment."""
    regex = re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
    if anchored or "/" in pattern:
        return re.fullmatch(regex, rel_posix) is not None
    return any(re.fullmatch(regex, part) for part in rel_posix.split("/"))


def _pure_name(rel_posix: str) -> str:
    """Return basename of a POSIX relative path."""
    idx = rel_posix.rfind("/")
    return rel_posix if idx == -1 else rel_posix[idx + 1 :]


def _junction_detection_available() -> bool:
    """Return True when this interpreter exposes reliable junction detection."""
    return callable(getattr(os.path, "isjunction", None))


def _is_link_or_junction(path: Path) -> bool:
    """Return True if path is a symlink or Windows directory junction."""
    if path.is_symlink():
        return True
    is_junc = getattr(os.path, "isjunction", None)
    if is_junc is not None:
        return bool(is_junc(path))
    try:
        import stat

        attrs = getattr(os.lstat(path), "st_file_attributes", 0)
        return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    except OSError:
        return False


def _iter_files_git(
    repo_root: Path, extensions: tuple[str, ...]
) -> list[Path] | None:
    """List non-ignored source files via ``git ls-files`` when in a git repository."""
    dot_git = repo_root / ".git"
    if not (dot_git.is_file() or (dot_git / "HEAD").is_file()):
        return None
    git_bin = shutil.which("git")
    if git_bin is None:
        return None
    try:
        proc = subprocess.run(
            [
                git_bin,
                "-C",
                str(repo_root),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(
            f"[blastradius] warning: git ls-files failed; falling back to directory walk: {exc}",
            file=sys.stderr,
        )
        return None
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        print(
            f"[blastradius] warning: git ls-files exited {proc.returncode}; "
            f"falling back to walk: {err}",
            file=sys.stderr,
        )
        return None

    files: list[Path] = []
    seen_files: set[str] = set()
    repo_root_resolved = repo_root.resolve()
    can_detect_junctions = _junction_detection_available()
    dir_cache: dict[str, Path | None] = {"": repo_root}

    def _resolve_parent_dir(parts: list[str]) -> Path | None:
        if len(parts) <= 1:
            return repo_root
        parent_key = "/".join(parts[:-1])
        if parent_key in dir_cache:
            return dir_cache[parent_key]
        cur = repo_root
        prefix_parts: list[str] = []
        for seg in parts[:-1]:
            prefix_parts.append(seg)
            key = "/".join(prefix_parts)
            if key in dir_cache:
                cached = dir_cache[key]
                if cached is None:
                    dir_cache[parent_key] = None
                    return None
                cur = cached
                continue
            cand = cur / seg
            if _is_link_or_junction(cand) or not can_detect_junctions:
                try:
                    resolved_dir = cand.resolve()
                except OSError as exc:
                    print(f"[blastradius] warning: cannot resolve {key}: {exc}", file=sys.stderr)
                    dir_cache[key] = None
                    dir_cache[parent_key] = None
                    return None
                if not resolved_dir.is_relative_to(repo_root_resolved):
                    print(
                        f"[blastradius] warning: skipping symlink outside repo_root: {key}",
                        file=sys.stderr,
                    )
                    dir_cache[key] = None
                    dir_cache[parent_key] = None
                    return None
                cur = resolved_dir
            else:
                cur = cand
            dir_cache[key] = cur
        return cur

    for raw_entry in proc.stdout.split(b"\x00"):
        if not raw_entry:
            continue
        try:
            rel_posix = raw_entry.decode("utf-8")
        except UnicodeDecodeError as exc:
            print(
                f"[blastradius] warning: skipping non-UTF-8 path from git ls-files: {exc}",
                file=sys.stderr,
            )
            continue
        if not _matches_extensions(rel_posix, extensions):
            continue
        parts = rel_posix.split("/")
        if any(seg in ("", ".", "..") for seg in parts):
            continue
        if any(should_skip_dir(seg) for seg in parts[:-1]):
            continue
        resolved_parent = _resolve_parent_dir(parts)
        if resolved_parent is None:
            continue
        fpath = repo_root.joinpath(*parts)
        try:
            st = os.lstat(fpath)
        except OSError:
            continue
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        is_reparse = stat.S_ISLNK(st.st_mode) or bool(
            getattr(st, "st_file_attributes", 0) & reparse_flag
        )
        if is_reparse:
            try:
                resolved = fpath.resolve()
            except OSError as exc:
                print(f"[blastradius] warning: cannot resolve {rel_posix}: {exc}", file=sys.stderr)
                continue
            if not resolved.is_relative_to(repo_root):
                print(
                    f"[blastradius] warning: skipping symlink outside repo_root: {rel_posix}",
                    file=sys.stderr,
                )
                continue
            if not resolved.is_file():
                continue
            real_key = str(resolved)
        else:
            if not stat.S_ISREG(st.st_mode):
                continue
            real_key = str(resolved_parent / parts[-1])
        if real_key in seen_files:
            continue
        seen_files.add(real_key)
        files.append(fpath)

    return sorted(files, key=lambda p: posix_rel(p, repo_root))


def _iter_files_walk(repo_root: Path, extensions: tuple[str, ...]) -> list[Path]:
    """Walk repo_root directly with a documented fallback subset of .gitignore rules."""
    rules = _load_gitignore_rules(repo_root)
    files: list[Path] = []
    seen_dirs: set[str] = set()
    seen_files: set[str] = set()
    repo_root_resolved = repo_root.resolve()

    for dirpath, dirnames, filenames in os.walk(repo_root, followlinks=False):
        dp = Path(dirpath)
        try:
            real_dir = str(dp.resolve())
        except OSError as exc:
            print(f"[blastradius] warning: cannot resolve directory {dp}: {exc}", file=sys.stderr)
            dirnames.clear()
            continue
        if not Path(real_dir).is_relative_to(repo_root_resolved) or real_dir in seen_dirs:
            dirnames.clear()
            continue
        seen_dirs.add(real_dir)

        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if should_skip_dir(d):
                continue
            sub_path = dp / d
            if _is_link_or_junction(sub_path):
                # Never follow directory symlinks during the fallback walk.
                continue
            rel = posix_rel(sub_path, repo_root)
            if _is_gitignored(rel, is_dir=True, rules=rules):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if not _matches_extensions(fname, extensions):
                continue
            fpath = dp / fname
            rel = posix_rel(fpath, repo_root)
            if _is_gitignored(rel, is_dir=False, rules=rules):
                continue
            if _is_link_or_junction(fpath):
                try:
                    resolved = fpath.resolve()
                except OSError as exc:
                    print(
                        f"[blastradius] warning: cannot resolve symlink {rel}: {exc}",
                        file=sys.stderr,
                    )
                    continue
                if not resolved.is_relative_to(repo_root):
                    print(
                        f"[blastradius] warning: skipping symlink outside repo_root: {rel}",
                        file=sys.stderr,
                    )
                    continue
                real_file = str(resolved)
                if real_file in seen_files:
                    continue
                seen_files.add(real_file)
            files.append(fpath)

    return files


def iter_source_files(
    repo_root: Path,
    extensions: tuple[str, ...] = SUPPORTED_EXTENSIONS,
) -> list[Path]:
    """Walk repo_root safely and yield non-ignored source files in sorted order."""
    repo_root = repo_root.resolve()
    git_files = _iter_files_git(repo_root, extensions)
    if git_files is not None:
        return git_files
    return _iter_files_walk(repo_root, extensions)


def iter_python_files(repo_root: Path) -> list[Path]:
    """Walk repo_root safely and yield non-ignored .py files in sorted order."""
    return iter_source_files(repo_root, extensions=PYTHON_EXTENSIONS)


def _expr_name(node: ast.expr) -> str | None:
    """Extract dotted name from Name, Attribute, or super().attr expression."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        if (
            isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "super"
        ):
            return f"super().{node.attr}"
        parts: list[str] = []
        cur: ast.expr = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            return ".".join(reversed(parts))
    return None


def _annotated_type_name(annotation: ast.expr) -> str | None:
    """Return dotted type name, unwrapping ``Annotated[T, ...]`` when present."""
    if isinstance(annotation, ast.Subscript):
        outer = _expr_name(annotation.value)
        if outer and outer.rsplit(".", 1)[-1] == "Annotated":
            if isinstance(annotation.slice, ast.Tuple) and annotation.slice.elts:
                return _expr_name(annotation.slice.elts[0])
    return _expr_name(annotation)


def _decorator_name(node: ast.expr) -> str:
    """Extract a human-readable decorator name from an AST node."""
    if isinstance(node, ast.Call):
        return _decorator_name(node.func)
    name = _expr_name(node)
    return name if name is not None else "<complex>"


def _annotated_arg(arg: ast.arg, param_anns: dict[str, str] | None = None) -> str:
    """Format a single argument with its type annotation if present."""
    if param_anns is not None and arg.arg in param_anns:
        return f"{arg.arg}: {param_anns[arg.arg]}"
    if arg.annotation:
        return f"{arg.arg}: {ast.unparse(arg.annotation)}"
    return arg.arg


def _signature_str(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    param_anns: dict[str, str] | None = None,
    ret_str: str | None = None,
) -> str:
    """Build a signature string from a function AST node."""
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args = node.args
    parts: list[str] = [_annotated_arg(a, param_anns) for a in args.posonlyargs]
    if args.posonlyargs:
        parts.append("/")

    no_default_count = len(args.args) - len(args.defaults)
    for i, a in enumerate(args.args):
        s = _annotated_arg(a, param_anns)
        if i >= no_default_count:
            s += "=..."
        parts.append(s)

    if args.vararg:
        parts.append("*" + _annotated_arg(args.vararg, param_anns))
    elif args.kwonlyargs:
        parts.append("*")

    for i, a in enumerate(args.kwonlyargs):
        s = _annotated_arg(a, param_anns)
        if args.kw_defaults[i] is not None:
            s += "=..."
        parts.append(s)

    if args.kwarg:
        parts.append("**" + _annotated_arg(args.kwarg, param_anns))

    resolved_ret = ret_str if ret_str is not None else (
        ast.unparse(node.returns) if node.returns else ""
    )
    ret = f" -> {resolved_ret}" if resolved_ret else ""
    return f"{prefix} {node.name}({', '.join(parts)}){ret}"


def _param_annotations(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, str]:
    """Extract parameter name -> annotation string mappings."""
    result: dict[str, str] = {}
    all_args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
    if node.args.vararg:
        all_args.append(node.args.vararg)
    if node.args.kwarg:
        all_args.append(node.args.kwarg)
    for a in all_args:
        if a.annotation:
            result[a.arg] = ast.unparse(a.annotation)
    return result


def _first_docstring_line(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> str:
    """Extract the first line of the docstring, if present."""
    if (
        node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    ):
        return node.body[0].value.value.strip().split("\n")[0].strip()
    return ""


def _decorator_start_line(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> int:
    """Return the earliest line number, including decorators."""
    if node.decorator_list:
        return min(d.lineno for d in node.decorator_list)
    return node.lineno


def snippet_at(lines: list[str], line_num: int) -> str:
    """Return a 2-line code snippet starting at 1-based line_num."""
    if not lines or line_num < 1 or line_num > len(lines):
        return ""
    end = min(len(lines), line_num + 1)
    return "\n".join(lines[line_num - 1 : end])


_snippet_at = snippet_at


def _extract_type_names(annotation: ast.expr | None) -> list[str]:
    """Extract referenced symbol names from a type annotation AST."""
    if annotation is None:
        return []
    names: list[str] = []
    for sub in ast.walk(annotation):
        if isinstance(sub, ast.Name):
            names.append(sub.id)
        elif isinstance(sub, ast.Attribute):
            dotted = _expr_name(sub)
            if dotted:
                names.append(dotted)
    return names


_MUTATING_METHODS: frozenset[str] = frozenset({
    "add",
    "append",
    "clear",
    "discard",
    "extend",
    "insert",
    "pop",
    "remove",
    "setdefault",
    "update",
})
_HTTP_VERBS: frozenset[str] = frozenset({"get", "post", "put", "patch", "delete"})


def _collect_py_module_globals(tree: ast.Module) -> set[str]:
    """Collect names assigned at module top level so forward-referenced mutations resolve."""
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            names.add(stmt.target.id)
    return names


def _first_str_arg(node: ast.Call, kw_name: str = "key") -> str | None:
    """Return first constant string argument or named keyword string argument."""
    if node.args and isinstance(node.args[0], ast.Constant):
        val = node.args[0].value
        if isinstance(val, str) and val.strip():
            return val.strip()
    for kw in node.keywords:
        if kw.arg == kw_name and isinstance(kw.value, ast.Constant):
            val = kw.value.value
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _extract_env_key_from_call(node: ast.Call) -> tuple[str, str] | None:
    """Return (env_key, access_kind) for os.getenv / os.environ.* calls."""
    raw = _expr_name(node.func)
    if raw in ("os.getenv", "os.environ.get"):
        key = _first_str_arg(node, "key")
        return (key, "read") if key else None
    if raw in ("os.environ.setdefault", "os.environ.pop"):
        key = _first_str_arg(node, "key")
        return (key, "write") if key else None
    return None


def _extract_env_key_from_subscript(node: ast.Subscript) -> tuple[str, str] | None:
    """Return (env_key, access_kind) for os.environ['KEY'] reads/writes."""
    if _expr_name(node.value) != "os.environ":
        return None
    if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
        key = node.slice.value.strip()
        if not key:
            return None
        kind = "write" if isinstance(node.ctx, (ast.Store, ast.Del)) else "read"
        return key, kind
    return None


def _normalize_url_path(raw_path: str) -> str | None:
    """Extract normalized path if raw_path is an API route path or URL."""
    cleaned = raw_path.strip()
    if cleaned.startswith(("http://", "https://")):
        parsed = urlparse(cleaned)
        return parsed.path or "/"
    if cleaned.startswith("/"):
        return cleaned.split("?", 1)[0]
    return None


def _extract_py_route_endpoints(
    decorators: list[ast.expr],
    symbol_qn: str,
    func_name: str,
    posix_file: str,
    line: int,
) -> list[ContractEndpoint]:
    """Extract HTTP/RPC server endpoints from Python function decorators."""
    endpoints: list[ContractEndpoint] = []
    for dec in decorators:
        if not isinstance(dec, ast.Call):
            continue
        raw = _expr_name(dec.func)
        if not raw:
            continue
        suffix = raw.rsplit(".", 1)[-1].lower()
        if suffix == "tool":
            endpoints.append(
                ContractEndpoint(
                    protocol="rpc",
                    role="server",
                    method="RPC",
                    path=func_name,
                    symbol=symbol_qn,
                    file=posix_file,
                    line=line,
                )
            )
            continue
        if suffix not in _HTTP_VERBS and suffix != "route":
            continue
        raw_path = _first_str_arg(dec, "path")
        if not raw_path:
            continue
        norm_path = _normalize_url_path(raw_path)
        if not norm_path:
            continue
        methods = [suffix.upper()] if suffix in _HTTP_VERBS else ["ANY"]
        if suffix == "route":
            for kw in dec.keywords:
                if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                    extracted = [
                        elt.value.strip().upper()
                        for elt in kw.value.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    ]
                    if extracted:
                        methods = extracted
        for meth in methods:
            endpoints.append(
                ContractEndpoint(
                    protocol="http",
                    role="server",
                    method=meth,
                    path=norm_path,
                    symbol=symbol_qn,
                    file=posix_file,
                    line=line,
                )
            )
    return endpoints


def _extract_py_client_endpoint(
    node: ast.Call,
    symbol_qn: str,
    posix_file: str,
) -> ContractEndpoint | None:
    """Extract outbound HTTP client call endpoints such as requests.get('/api/...')."""
    raw = _expr_name(node.func)
    if not raw or "." not in raw:
        return None
    suffix = raw.rsplit(".", 1)[-1].lower()
    if suffix not in _HTTP_VERBS and suffix != "request":
        return None
    if suffix == "request":
        if len(node.args) < 2 or not isinstance(node.args[0], ast.Constant):
            return None
        if not isinstance(node.args[0].value, str) or not isinstance(node.args[1], ast.Constant):
            return None
        if not isinstance(node.args[1].value, str):
            return None
        method = node.args[0].value.strip().upper()
        norm_path = _normalize_url_path(node.args[1].value)
    else:
        method = suffix.upper()
        raw_path = _first_str_arg(node, "url")
        norm_path = _normalize_url_path(raw_path) if raw_path else None
    if not norm_path:
        return None
    return ContractEndpoint(
        protocol="http",
        role="client",
        method=method,
        path=norm_path,
        symbol=symbol_qn,
        file=posix_file,
        line=node.lineno,
    )


def _target_names(node: ast.expr) -> set[str]:
    """Return names bound by an assignment, loop, or pattern target."""
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Starred):
        return _target_names(node.value)
    if isinstance(node, (ast.Tuple, ast.List)):
        names: set[str] = set()
        for elt in node.elts:
            names.update(_target_names(elt))
        return names
    return set()


def _collect_python_local_bindings(body: list[ast.stmt]) -> set[str]:
    """Collect names bound in a function body without descending into nested scopes."""
    bound: set[str] = set()
    declared_global: set[str] = set()
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
            continue
        if isinstance(node, ast.Lambda):
            continue
        if isinstance(node, ast.comprehension):
            stack.append(node.iter)
            stack.extend(node.ifs)
            continue
        if isinstance(node, ast.Global):
            declared_global.update(node.names)
            continue
        if isinstance(node, ast.Nonlocal):
            bound.update(node.names)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound.add(alias.asname or alias.name.split(".")[0])
            continue
        if isinstance(node, ast.Assign):
            for target in node.targets:
                bound.update(_target_names(target))
        elif isinstance(node, ast.AnnAssign):
            bound.update(_target_names(node.target))
        elif isinstance(node, ast.AugAssign):
            bound.update(_target_names(node.target))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            bound.update(_target_names(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    bound.update(_target_names(item.optional_vars))
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                bound.add(node.name)
        elif isinstance(node, ast.NamedExpr):
            bound.update(_target_names(node.target))
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                bound.update(_target_names(target))
        elif isinstance(node, ast.MatchAs):
            if node.name:
                bound.add(node.name)
        elif isinstance(node, ast.MatchStar):
            if node.name:
                bound.add(node.name)
        elif isinstance(node, ast.MatchMapping):
            if node.rest:
                bound.add(node.rest)
        stack.extend(ast.iter_child_nodes(node))
    return bound - declared_global


class _FactExtractor(ast.NodeVisitor):
    """AST visitor extracting definitions, imports, calls, and local type hints."""

    def __init__(
        self,
        file_posix: str,
        lines: list[str],
        module_globals: set[str] | None = None,
    ) -> None:
        self.file = file_posix
        self._lines = lines
        self.facts = FileFacts(file=file_posix, line_count=len(lines))
        self._scope_stack: list[str] = []
        self._kind_stack: list[str] = []
        self._local_types_stack: list[dict[str, str]] = [{}]
        self._function_bindings_stack: list[set[str]] = []
        self._module_globals: set[str] = set(module_globals or ())

    @property
    def _current_scope(self) -> str:
        return ".".join(self._scope_stack)

    @property
    def _current_locals(self) -> dict[str, str]:
        return self._local_types_stack[-1]

    def _is_locally_shadowed(self, name: str) -> bool:
        """True when a name is bound by a parameter or local assignment."""
        if name in ("self", "super"):
            return False
        return any(name in bindings for bindings in self._function_bindings_stack)

    def _make_qualified(self, name: str) -> str:
        module_prefix = module_path_for_file(self.file)
        enclosing_kind = self._kind_stack[-1] if self._kind_stack else None
        if self._scope_stack:
            if enclosing_kind in ("function", "method"):
                return f"{module_prefix}.{'.'.join(self._scope_stack)}.<locals>.{name}"
            return f"{module_prefix}.{'.'.join(self._scope_stack)}.{name}"
        return f"{module_prefix}.{name}"

    def _record_type_refs(self, expr: ast.expr | None, line: int) -> None:
        snippet = _snippet_at(self._lines, line)
        for name in _extract_type_names(expr):
            self.facts.type_refs.append(
                TypeRef(
                    raw_name=name,
                    file=self.file,
                    line=line,
                    enclosing_function=self._current_scope,
                    snippet=snippet,
                )
            )

    def _record_decorators(
        self, decorators: list[ast.expr], scope_for_call: str
    ) -> None:
        for dec in decorators:
            if isinstance(dec, ast.Call):
                # visit_Call handles the Call expression when generic_visit isn't skipped,
                # but decorators are outside node.body so visit explicitly at enclosing scope.
                name = _expr_name(dec.func)
            else:
                name = _expr_name(dec)
            if name:
                self.facts.calls.append(
                    CallSite(
                        raw_name=name,
                        file=self.file,
                        line=dec.lineno,
                        enclosing_function=scope_for_call,
                        snippet=_snippet_at(self._lines, dec.lineno),
                        locally_shadowed=self._is_locally_shadowed(name.split(".", 1)[0]),
                    )
                )

    def visit_Lambda(self, node: ast.Lambda) -> None:
        """Visit a lambda body with its parameters marked as local bindings."""
        args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
        names = {a.arg for a in args}
        if node.args.vararg is not None:
            names.add(node.args.vararg.arg)
        if node.args.kwarg is not None:
            names.add(node.args.kwarg.arg)
        self._function_bindings_stack.append(names)
        self.visit(node.body)
        self._function_bindings_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        enclosing_kind = self._kind_stack[-1] if self._kind_stack else None
        kind = "method" if enclosing_kind == "class" else "function"
        qname = self._make_qualified(node.name)
        ret_str = ast.unparse(node.returns) if node.returns else ""
        param_anns = _param_annotations(node)

        # Decorators execute in the enclosing scope when the function is defined.
        self._record_decorators(node.decorator_list, self._current_scope)
        self.facts.contract_endpoints.extend(
            _extract_py_route_endpoints(
                node.decorator_list,
                qname,
                node.name,
                self.file,
                node.lineno,
            )
        )

        self.facts.definitions.append(
            Definition(
                name=node.name,
                qualified_name=qname,
                file=self.file,
                line_start=_decorator_start_line(node),
                line_end=getattr(node, "end_lineno", None) or node.lineno,
                kind=kind,
                signature=_signature_str(node, param_anns=param_anns, ret_str=ret_str),
                docstring=_first_docstring_line(node),
                decorators=[_decorator_name(d) for d in node.decorator_list],
                parameter_annotations=param_anns,
                return_annotation=ret_str,
            )
        )

        # Enter function scope with parameter type annotations recorded locally
        local_types: dict[str, str] = {}
        all_args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
        parameter_names = {a.arg for a in all_args}
        if node.args.vararg is not None:
            parameter_names.add(node.args.vararg.arg)
        if node.args.kwarg is not None:
            parameter_names.add(node.args.kwarg.arg)
        for a in all_args:
            if a.annotation:
                ann_name = _annotated_type_name(a.annotation)
                if ann_name:
                    local_types[a.arg] = ann_name

        pushed_locals = enclosing_kind in ("function", "method")
        if pushed_locals:
            self._scope_stack.append("<locals>")
        self._scope_stack.append(node.name)
        self._kind_stack.append(kind)
        self._local_types_stack.append(local_types)
        local_bindings = parameter_names | _collect_python_local_bindings(node.body)
        self._function_bindings_stack.append(local_bindings)

        for a in all_args:
            if a.annotation:
                self._record_type_refs(a.annotation, a.lineno)
        if node.returns:
            self._record_type_refs(node.returns, node.lineno)

        for stmt in node.body:
            self.visit(stmt)

        self._function_bindings_stack.pop()
        self._local_types_stack.pop()
        self._kind_stack.pop()
        self._scope_stack.pop()
        if pushed_locals:
            self._scope_stack.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        enclosing_kind = self._kind_stack[-1] if self._kind_stack else None
        qname = self._make_qualified(node.name)
        self._record_decorators(node.decorator_list, self._current_scope)

        bases: list[str] = []
        for base in node.bases:
            try:
                bases.append(ast.unparse(base))
            except (ValueError, SyntaxError, RecursionError, TypeError) as exc:
                print(
                    f"[blastradius] warning: cannot unparse base class in {self.file}: {exc}",
                    file=sys.stderr,
                )
                bases.append("<complex>")

        self.facts.definitions.append(
            Definition(
                name=node.name,
                qualified_name=qname,
                file=self.file,
                line_start=_decorator_start_line(node),
                line_end=getattr(node, "end_lineno", None) or node.lineno,
                kind="class",
                signature=f"class {node.name}",
                docstring=_first_docstring_line(node),
                decorators=[_decorator_name(d) for d in node.decorator_list],
                base_classes=bases,
            )
        )

        pushed_locals = enclosing_kind in ("function", "method")
        if pushed_locals:
            self._scope_stack.append("<locals>")
        self._scope_stack.append(node.name)
        self._kind_stack.append("class")
        self._local_types_stack.append({})
        for stmt in node.body:
            self.visit(stmt)
        self._local_types_stack.pop()
        self._kind_stack.pop()
        self._scope_stack.pop()
        if pushed_locals:
            self._scope_stack.pop()

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.facts.imports.append(
                ImportInfo(
                    module=alias.name,
                    names=[(alias.name, alias.asname)],
                    file=self.file,
                    line=node.lineno,
                    is_from=False,
                )
            )

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        full_module = ("." * (node.level or 0)) + module
        names = [(alias.name, alias.asname) for alias in node.names]
        self.facts.imports.append(
            ImportInfo(
                module=full_module,
                names=names,
                file=self.file,
                line=node.lineno,
                is_from=True,
            )
        )

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name):
            ann_name = _annotated_type_name(node.annotation)
            if ann_name:
                self._current_locals[node.target.id] = ann_name
            if not self._scope_stack and node.value is not None:
                try:
                    value_src = ast.unparse(node.value)
                except (ValueError, SyntaxError, RecursionError, TypeError):
                    value_src = "<complex>"
                self.facts.assignments.append(
                    Assignment(
                        name=node.target.id,
                        file=self.file,
                        line=node.lineno,
                        value_source=value_src,
                    )
                )
        self._record_type_refs(node.annotation, node.lineno)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        # Track local constructor assignments: var = ClassName(...)
        if isinstance(node.value, ast.Call):
            callee = _expr_name(node.value.func)
            if callee:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self._current_locals[target.id] = callee

        if self._scope_stack:
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id in self._module_globals
                ):
                    self.facts.state_accesses.append(
                        StateAccess(
                            symbol_name=target.value.id,
                            file=self.file,
                            line=node.lineno,
                            enclosing_function=self._current_scope,
                            access_kind="mutated_global",
                            snippet=_snippet_at(self._lines, node.lineno),
                        )
                    )
        else:
            for target in node.targets:
                if isinstance(target, ast.Name):
                    try:
                        value_src = ast.unparse(node.value)
                    except (ValueError, SyntaxError, RecursionError, TypeError) as exc:
                        print(
                            f"[blastradius] warning: cannot unparse assign in {self.file}: {exc}",
                            file=sys.stderr,
                        )
                        value_src = "<complex>"
                    self.facts.assignments.append(
                        Assignment(
                            name=target.id,
                            file=self.file,
                            line=node.lineno,
                            value_source=value_src,
                        )
                    )
        self.generic_visit(node)

    def visit_Global(self, node: ast.Global) -> None:
        if self._scope_stack:
            for name in node.names:
                self.facts.state_accesses.append(
                    StateAccess(
                        symbol_name=name,
                        file=self.file,
                        line=node.lineno,
                        enclosing_function=self._current_scope,
                        access_kind="global_stmt",
                        snippet=_snippet_at(self._lines, node.lineno),
                    )
                )
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if self._scope_stack:
            var_name: str | None = None
            if isinstance(node.target, ast.Name):
                var_name = node.target.id
            elif isinstance(node.target, ast.Subscript) and isinstance(
                node.target.value, ast.Name
            ):
                var_name = node.target.value.id
            if var_name and var_name in self._module_globals:
                self.facts.state_accesses.append(
                    StateAccess(
                        symbol_name=var_name,
                        file=self.file,
                        line=node.lineno,
                        enclosing_function=self._current_scope,
                        access_kind="mutated_global",
                        snippet=_snippet_at(self._lines, node.lineno),
                    )
                )
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        env_hit = _extract_env_key_from_subscript(node)
        if env_hit is not None:
            key, kind = env_hit
            self.facts.env_refs.append(
                EnvKeyRef(
                    key=key,
                    file=self.file,
                    line=node.lineno,
                    enclosing_function=self._current_scope,
                    access_kind=kind,
                    snippet=_snippet_at(self._lines, node.lineno),
                )
            )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        raw = _expr_name(node.func)
        if raw is not None:
            receiver_type = ""
            if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                receiver_type = self._current_locals.get(node.func.value.id, "")
            self.facts.calls.append(
                CallSite(
                    raw_name=raw,
                    file=self.file,
                    line=node.lineno,
                    enclosing_function=self._current_scope,
                    snippet=_snippet_at(self._lines, node.lineno),
                    receiver_type=receiver_type,
                    locally_shadowed=self._is_locally_shadowed(raw.split(".", 1)[0]),
                )
            )
        env_hit = _extract_env_key_from_call(node)
        if env_hit is not None:
            key, kind = env_hit
            self.facts.env_refs.append(
                EnvKeyRef(
                    key=key,
                    file=self.file,
                    line=node.lineno,
                    enclosing_function=self._current_scope,
                    access_kind=kind,
                    snippet=_snippet_at(self._lines, node.lineno),
                )
            )
        if (
            self._scope_stack
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in self._module_globals
            and node.func.attr in _MUTATING_METHODS
        ):
            self.facts.state_accesses.append(
                StateAccess(
                    symbol_name=node.func.value.id,
                    file=self.file,
                    line=node.lineno,
                    enclosing_function=self._current_scope,
                    access_kind="mutated_global",
                    snippet=_snippet_at(self._lines, node.lineno),
                )
            )
        mod_prefix = module_path_for_file(self.file)
        sym_qn = f"{mod_prefix}.{self._current_scope}" if self._current_scope else mod_prefix
        client_ep = _extract_py_client_endpoint(node, sym_qn, self.file)
        if client_ep is not None:
            self.facts.contract_endpoints.append(client_ep)
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        # Capture dotted string literals (e.g. mock.patch("pkg.mod.fn")) for low-confidence refs.
        if isinstance(node.value, str) and "." in node.value and " " not in node.value:
            val = node.value.strip()
            if all(part.isidentifier() for part in val.split(".")):
                self.facts.string_refs.append((val, node.lineno, self._current_scope))


def read_source_file(
    filepath: Path, repo_root: Path, raw_bytes: bytes | None = None
) -> tuple[str, str | None, list[str], list[str]]:
    """Validate containment, size, binary NULs, and UTF-8 decoding for a source file.

    Returns ``(posix_rel_path, normalized_source_or_none, lines, warnings)``.
    """
    repo_root_resolved = repo_root.resolve()
    try:
        posix = posix_rel(filepath, repo_root)
    except ValueError:
        posix = filepath.name

    try:
        resolved_path = filepath.resolve()
    except OSError as exc:
        msg = f"cannot resolve {posix}: {exc}"
        print(f"[blastradius] warning: {msg}", file=sys.stderr)
        return posix, None, [], [msg]

    if not resolved_path.is_relative_to(repo_root_resolved):
        msg = f"skipping file outside repo_root: {posix}"
        print(f"[blastradius] warning: {msg}", file=sys.stderr)
        return posix, None, [], [msg]

    posix = posix_rel(resolved_path, repo_root_resolved)
    try:
        size = filepath.stat().st_size
        if size > MAX_FILE_BYTES:
            msg = f"skipping oversized file {posix} ({size} bytes)"
            print(f"[blastradius] warning: {msg}", file=sys.stderr)
            return posix, None, [], [msg]
        raw = raw_bytes if raw_bytes is not None else filepath.read_bytes()
    except OSError as exc:
        msg = f"cannot read {posix}: {exc}"
        print(f"[blastradius] warning: {msg}", file=sys.stderr)
        return posix, None, [], [msg]

    if len(raw) > MAX_FILE_BYTES:
        msg = f"skipping oversized file {posix} ({len(raw)} bytes)"
        print(f"[blastradius] warning: {msg}", file=sys.stderr)
        return posix, None, [], [msg]

    if b"\x00" in raw[:_BINARY_CHECK_BYTES]:
        msg = f"skipping binary file {posix}"
        print(f"[blastradius] warning: {msg}", file=sys.stderr)
        return posix, None, [], [msg]

    try:
        decoded = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        msg = f"non-UTF-8 file {posix}: {exc}"
        print(f"[blastradius] warning: {msg}", file=sys.stderr)
        return posix, None, [], [msg]

    source = decoded.replace("\r\n", "\n").replace("\r", "\n")
    if not source:
        lines: list[str] = []
    elif source.endswith("\n"):
        lines = source[:-1].split("\n")
    else:
        lines = source.split("\n")
    return posix, source, lines, []


def parse_python_source(posix: str, source: str, lines: list[str]) -> FileFacts:
    """Parse already-decoded Python source text into FileFacts."""
    try:
        tree = ast.parse(source, filename=posix)
    except SyntaxError as exc:
        msg = f"syntax error in {posix}: {exc}"
        print(f"[blastradius] warning: {msg}", file=sys.stderr)
        return FileFacts(
            file=posix,
            language="python",
            warnings=[msg],
            parse_status="parse_error_stale",
            parse_error=msg,
        )

    mod_globals = _collect_py_module_globals(tree)
    extractor = _FactExtractor(posix, lines, module_globals=mod_globals)
    extractor.visit(tree)

    # Filter out @overload stubs when a concrete implementation exists in the same file.
    concrete_qnames = {
        d.qualified_name
        for d in extractor.facts.definitions
        if not any(dec == "overload" or dec.endswith(".overload") for dec in d.decorators)
    }
    extractor.facts.definitions = [
        d
        for d in extractor.facts.definitions
        if d.qualified_name not in concrete_qnames
        or not any(dec == "overload" or dec.endswith(".overload") for dec in d.decorators)
    ]

    from blastradius.extractors.blind_spots import extract_python_blind_spots
    from blastradius.extractors.db_sqlalchemy import extract_sqlalchemy_db
    from blastradius.extractors.fastapi_pydantic import extract_fastapi_pydantic
    from blastradius.extractors.models import finalize_blind_spots
    from blastradius.extractors.structured_types import extract_structured_types
    from blastradius.python_root_evidence import extract_sys_path_mutations

    mod_prefix = module_path_for_file(posix)
    extractor.facts.sys_path_mutations = extract_sys_path_mutations(tree, posix)
    fp = extract_fastapi_pydantic(tree, posix, mod_prefix, lines)
    extractor.facts.depends_refs.extend(fp.depends_refs)
    extractor.facts.router_inits.extend(fp.router_inits)
    extractor.facts.router_mounts.extend(fp.router_mounts)
    extractor.facts.mount_helpers.extend(fp.mount_helpers)
    extractor.facts.mount_helper_calls.extend(fp.mount_helper_calls)
    extractor.facts.route_declarations.extend(fp.route_declarations)
    extractor.facts.factory_returns.extend(fp.factory_returns)
    extractor.facts.pydantic_models.extend(fp.pydantic_models)
    extractor.facts.attr_accesses.extend(fp.attr_accesses)
    sa = extract_sqlalchemy_db(tree, posix, mod_prefix, lines)
    extractor.facts.db_table_defs.extend(sa.db_table_defs)
    extractor.facts.db_table_refs.extend(sa.db_table_refs)
    extractor.facts.definitions.extend(sa.definitions)
    st = extract_structured_types(tree, posix, mod_prefix)
    extractor.facts.structured_types.extend(st.structured_types)
    extractor.facts.structured_usages.extend(st.structured_usages)
    extractor.facts.blind_spots = list(
        finalize_blind_spots([
            *extractor.facts.blind_spots,
            *sa.blind_spots,
            *extract_python_blind_spots(tree, posix, mod_prefix, lines),
        ])
    )
    return extractor.facts


def parse_file(
    filepath: Path, repo_root: Path, raw_bytes: bytes | None = None
) -> FileFacts:
    """Parse a single Python or TypeScript/JS file into normalized FileFacts."""
    posix, source, lines, warnings = read_source_file(filepath, repo_root, raw_bytes)
    lang = language_for_file(posix)
    if source is None:
        return FileFacts(file=posix, language=lang, warnings=warnings)

    if lang == "prisma":
        from blastradius.extractors.db_ts_orm import parse_prisma_schema

        return parse_prisma_schema(posix, source, lines)

    if lang == "typescript" or posix.endswith((".mjs", ".cjs")):
        from blastradius.ts_parser import parse_ts_source

        return parse_ts_source(posix, source, lines)

    return parse_python_source(posix, source, lines)


def index_repo(repo_root: Path) -> dict[str, FileFacts]:
    """Walk a repository and extract per-file AST facts for all supported files."""
    repo_root = repo_root.resolve()
    facts_by_file: dict[str, FileFacts] = {}
    parsed = 0
    for fpath in iter_source_files(repo_root):
        facts = parse_file(fpath, repo_root)
        facts_by_file[facts.file] = facts
        parsed += 1
        # Parsing creates large, cyclic AST/extractor graphs.  Refcounting
        # releases the usual case, while periodic collection bounds cyclic
        # garbage without retaining source buffers across the repository walk.
        if parsed % 128 == 0:
            gc.collect()
    gc.collect()
    return facts_by_file
