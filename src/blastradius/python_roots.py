"""Python execution-context resolution.

Maps each Python file to a ``PythonExecutionContext`` built from evidenced
roots (see ``python_root_evidence.py``).  Files that perform ``sys.path``
mutations establish an entrypoint context scoped to their enclosing directory;
every other Python file inherits the most specific (longest) ancestor scope.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from blastradius.indexer import FileFacts

from blastradius.config_io import read_contained_config_bytes
from blastradius.python_root_evidence import (
    RootEvidence,
    _discover_dockerfile_roots,
    _discover_pyproject_roots,
    _discover_sys_path_evidence,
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


def build_contexts(
    repo_root: Path,
    file_facts: dict[str, FileFacts],
) -> dict[str, PythonExecutionContext]:
    """Build a ``PythonExecutionContext`` for every Python file in ``file_facts``.

    Files that perform ``sys.path`` mutations establish a production context
    scoped to their enclosing directory.  ``[tool.pytest.ini_options].pythonpath``
    applies strictly to test files and never leaks into production resolution.
    """
    repo_root = repo_root.resolve()
    py_evidences, py_roots, py_warnings = _discover_pyproject_roots(repo_root)
    docker_evidences, docker_roots, docker_warnings = _discover_dockerfile_roots(repo_root)

    scope_contexts: dict[str, PythonExecutionContext] = {}
    for posix_file, facts in sorted(file_facts.items()):
        if facts.language != "python" or facts.parse_status != "ok":
            continue
        data_bytes, reason = read_contained_config_bytes(repo_root, repo_root / posix_file)
        if reason is not None or data_bytes is None:
            continue
        try:
            source = data_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            continue
        evidences, roots, warnings = _discover_sys_path_evidence(posix_file, source, repo_root)
        if not evidences and not warnings:
            continue
        scope_dir = str(PurePosixPath(posix_file).parent)
        prod_evidences = list(evidences) + list(docker_evidences)
        ordered = _dedupe_roots(list(roots) + list(docker_roots))
        by_root = {r: len(ordered) - i for i, r in enumerate(ordered)}
        final_evidences = [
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
        ]
        final_evidences.sort(key=lambda e: (-e.priority, e.source_file, e.line))
        scope_contexts[scope_dir] = PythonExecutionContext(
            context_id=scope_dir,
            scope_dir=scope_dir,
            search_roots=ordered,
            evidence=tuple(final_evidences),
            warnings=tuple(list(warnings) + list(docker_warnings)),
        )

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

    default_prod = PythonExecutionContext(
        context_id="",
        scope_dir=".",
        search_roots=_dedupe_roots(list(docker_roots)),
        evidence=tuple(docker_evidences),
        warnings=tuple(list(docker_warnings) + list(py_warnings)),
    )
    for posix_file, facts in sorted(file_facts.items()):
        if facts.language != "python":
            continue
        prod_ctx = scope_contexts.get(_scope_for(posix_file) or "", default_prod)
        if _is_py_test_file(posix_file) and (py_roots or py_warnings):
            test_roots = _dedupe_roots(list(py_roots) + list(prod_ctx.search_roots))
            contexts[posix_file] = PythonExecutionContext(
                context_id=f"test:{prod_ctx.context_id}",
                scope_dir=prod_ctx.scope_dir,
                search_roots=test_roots,
                evidence=tuple(list(py_evidences) + list(prod_ctx.evidence)),
                warnings=tuple(list(py_warnings) + list(prod_ctx.warnings)),
            )
        else:
            contexts[posix_file] = prod_ctx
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
