"""Python execution-context resolution.

Maps each Python file to a ``PythonExecutionContext`` built from evidenced
roots (see ``python_root_evidence.py``).  Files that perform ``sys.path``
mutations establish an entrypoint context scoped to their enclosing directory;
every other Python file inherits the most specific (longest) ancestor scope.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from blastradius.indexer import FileFacts

from blastradius.python_root_evidence import (
    RootEvidence,
    _discover_dockerfile_roots,
    _discover_pyproject_roots,
    _iter_contained_files,
    resolve_sys_path_evidence,
)


@dataclass(frozen=True)
class PythonExecutionContext:
    """Execution context for a Python file: the roots on its ``sys.path``."""

    context_id: str
    scope_dir: str
    search_roots: tuple[str, ...]
    evidence: tuple[RootEvidence, ...]
    warnings: tuple[str, ...] = field(default_factory=tuple)


def _is_py_test_file(posix_file: str) -> bool:
    name = PurePosixPath(posix_file).name
    return (
        posix_file.startswith("tests/")
        or "/tests/" in posix_file
        or name.startswith("test_")
        or name.endswith("_test.py")
    )


def _dedupe_roots(roots: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for r in roots:
        if r not in seen:
            seen.add(r)
            ordered.append(r)
    return tuple(ordered)


def _matches_scope(posix_file: str, scope_dir: str) -> bool:
    if scope_dir == ".":
        return True
    return posix_file == scope_dir or posix_file.startswith(scope_dir + "/")


def _scoped_evidences(
    evidences: tuple[RootEvidence, ...], posix_file: str
) -> list[RootEvidence]:
    matched = [e for e in evidences if _matches_scope(posix_file, e.scope_dir)]
    matched.sort(
        key=lambda e: (
            0 if e.scope_dir == "." else -len(PurePosixPath(e.scope_dir).parts),
            e.source_file,
            e.line,
        )
    )
    return matched


def build_contexts(
    repo_root: Path,
    file_facts: dict[str, FileFacts],
    *,
    known_files: Collection[str] | None = None,
) -> dict[str, PythonExecutionContext]:
    """Build a ``PythonExecutionContext`` for every Python file in ``file_facts``.

    Files that perform ``sys.path`` mutations establish a production context
    scoped to their enclosing directory.  ``[tool.pytest.ini_options].pythonpath``
    applies strictly to test files and never leaks into production resolution.
    Nested ``pyproject.toml`` / ``Dockerfile`` roots apply strictly within their
    closing ``scope_dir``.
    """
    root_resolved = repo_root.resolve()
    cfg_files = _iter_contained_files(
        root_resolved,
        frozenset({"pyproject.toml", "Dockerfile"}),
        prefixes=("Dockerfile.",),
        known_files=known_files,
    )
    py_files = [p for p in cfg_files if p.name == "pyproject.toml"]
    dk_files = [p for p in cfg_files if p.name != "pyproject.toml"]
    py_evidences, _py_roots, py_warnings = _discover_pyproject_roots(
        root_resolved, files=py_files
    )
    docker_evidences, _docker_roots, docker_warnings = _discover_dockerfile_roots(
        root_resolved, files=dk_files
    )
    prod_py_evidences = tuple(e for e in py_evidences if not e.test_only)
    test_py_evidences = tuple(e for e in py_evidences if e.test_only)

    dir_cache: dict[str, str | None] = {}
    scope_contexts: dict[
        str, tuple[tuple[str, ...], tuple[RootEvidence, ...], tuple[str, ...]]
    ] = {}
    for posix_file, facts in sorted(file_facts.items()):
        if facts.language != "python" or facts.parse_status != "ok":
            continue
        if not facts.sys_path_mutations:
            continue
        evidences, roots, warnings = resolve_sys_path_evidence(
            posix_file,
            facts.sys_path_mutations,
            root_resolved,
            dir_cache=dir_cache,
            root_resolved=root_resolved,
        )
        if not evidences and not warnings:
            continue
        scope_dir = str(PurePosixPath(posix_file).parent)
        scope_contexts[scope_dir] = (tuple(roots), tuple(evidences), tuple(warnings))

    contexts: dict[str, PythonExecutionContext] = {}
    scope_dirs = sorted(scope_contexts, key=len, reverse=True)

    def _scope_for(posix_file: str) -> str | None:
        if posix_file == ".":
            return "."
        for scope_dir in scope_dirs:
            if scope_dir == ".":
                return "."
            if posix_file == scope_dir or posix_file.startswith(scope_dir + "/"):
                return scope_dir
        return None

    ctx_cache: dict[tuple[str, tuple[tuple[str, str], ...], bool], PythonExecutionContext] = {}
    for posix_file, facts in sorted(file_facts.items()):
        if facts.language != "python":
            continue
        sys_scope = _scope_for(posix_file)
        is_test_f = _is_py_test_file(posix_file)
        test_evids = test_py_evidences if is_test_f else ()
        all_evids = (*prod_py_evidences, *docker_evidences, *test_evids)
        matched_scopes = tuple(
            (e.scope_dir, e.kind)
            for e in all_evids
            if _matches_scope(posix_file, e.scope_dir)
        )
        ckey = (sys_scope or "", matched_scopes, is_test_f)
        if (cached_ctx := ctx_cache.get(ckey)) is not None:
            contexts[posix_file] = cached_ctx
            continue
        sys_roots, sys_evid, sys_warn = scope_contexts.get(sys_scope or "", ((), (), ()))
        scoped_py_prod = _scoped_evidences(prod_py_evidences, posix_file)
        scoped_docker = _scoped_evidences(docker_evidences, posix_file)
        prod_evidences = list(sys_evid) + scoped_py_prod + scoped_docker
        prod_roots = _dedupe_roots(
            list(sys_roots) + [e.root_rel for e in (*scoped_py_prod, *scoped_docker)]
        )
        by_root = {r: len(prod_roots) - i for i, r in enumerate(prod_roots)}
        final_prod_evid = sorted(
            (
                RootEvidence(
                    root_rel=e.root_rel,
                    scope_dir=e.scope_dir,
                    kind=e.kind,
                    source_file=e.source_file,
                    line=e.line,
                    priority=by_root.get(e.root_rel, 0),
                    test_only=e.test_only,
                )
                for e in prod_evidences
            ),
            key=lambda e: (-e.priority, e.source_file, e.line),
        )
        prod_warns = tuple(list(sys_warn) + list(docker_warnings) + list(py_warnings))
        if is_test_f:
            scoped_test = _scoped_evidences(test_py_evidences, posix_file)
            if scoped_test:
                test_roots = _dedupe_roots(
                    [e.root_rel for e in scoped_test] + list(prod_roots)
                )
                built = PythonExecutionContext(
                    context_id=f"test:{sys_scope or ''}",
                    scope_dir=sys_scope or ".",
                    search_roots=test_roots,
                    evidence=tuple(scoped_test + final_prod_evid),
                    warnings=prod_warns,
                )
                ctx_cache[ckey] = built
                contexts[posix_file] = built
                continue
        built = PythonExecutionContext(
            context_id=sys_scope or "",
            scope_dir=sys_scope or ".",
            search_roots=prod_roots,
            evidence=tuple(final_prod_evid),
            warnings=prod_warns,
        )
        ctx_cache[ckey] = built
        contexts[posix_file] = built
    return contexts


def context_for_file(
    posix_file: str, contexts: dict[str, PythonExecutionContext]
) -> PythonExecutionContext:
    """Return the context for ``posix_file``, or an empty context."""
    return contexts.get(
        posix_file,
        PythonExecutionContext(
            context_id="", scope_dir=".", search_roots=(), evidence=()
        ),
    )


def _resolve_module_in_context(
    context: PythonExecutionContext,
    module_dotted: str,
    file_facts: dict[str, FileFacts],
    module_index: dict[str, str],
) -> str | None:
    """Resolve a dotted module name using context-scoped roots, then global index."""
    rel = module_dotted.replace(".", "/")
    for root in context.search_roots:
        if root == ".":
            candidates = [rel + ".py", rel + "/__init__.py", rel]
        else:
            candidates = [
                str(PurePosixPath(root, rel)) + ".py",
                str(PurePosixPath(root, rel, "__init__.py")),
                str(PurePosixPath(root, rel)),
            ]
        for cand in candidates:
            if cand in file_facts:
                return cand
    return module_index.get(module_dotted)
