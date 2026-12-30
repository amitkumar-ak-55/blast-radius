"""Import and name resolution — maps calls, type refs, and imports to definitions."""

from __future__ import annotations

import builtins
import json
import os
import sys
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from blastradius.extractors.db_resolver import DbContractRecord
    from blastradius.extractors.nextjs_resolver import BoundaryViolation

from blastradius.extractors.structured_types_inheritance import resolve_structured_inheritance
from blastradius.identity import DeclarationIndex
from blastradius.python_roots import (
    PythonExecutionContext,
    _resolve_module_in_context,
    build_contexts,
    context_for_file,
)
from blastradius.indexer import TS_EXTENSIONS, language_for_file, module_path_for_file

_BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins))
_JS_BUILTIN_NAMES: frozenset[str] = frozenset({
    "Array",
    "BigInt",
    "Boolean",
    "Date",
    "Error",
    "JSON",
    "Map",
    "Math",
    "Number",
    "Object",
    "Promise",
    "RegExp",
    "Set",
    "String",
    "Symbol",
    "URL",
    "URLSearchParams",
    "clearInterval",
    "clearTimeout",
    "console",
    "decodeURIComponent",
    "encodeURIComponent",
    "fetch",
    "isFinite",
    "isNaN",
    "parseFloat",
    "parseInt",
    "require",
    "setInterval",
    "setTimeout",
})
_TS_PROBE_EXTS: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx", ".d.ts")

if TYPE_CHECKING:
    from blastradius.extractors.models import (
        ComponentPropSpec,
        PydanticModelInfo,
        StructuredTypeInfo,
    )
    from blastradius.http_wrapper_trace import TracedHttpCall
    from blastradius.indexer import CallSite, ContractEndpoint, FileFacts


@dataclass
class ResolvedEdge:
    """A resolved reference between two symbols or modules."""

    source_file: str
    source_name: str  # caller qualified name or module path
    source_line: int
    target_file: str
    target_name: str  # callee qualified name
    edge_type: str
    confidence: str  # "direct" | "via-import" | "name-match-only"
    snippet: str = ""
    is_mock: bool = False
    source_key: str = ""
    target_key: str = ""
    candidate_group: str = ""


@dataclass
class ResolutionResult:
    """Output of reference resolution across a repository."""

    edges: list[ResolvedEdge]
    reexport_aliases: dict[str, str]  # exported qname -> canonical target qname
    candidate_targets: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    resolved_routes: dict[tuple[str, int, str], list[ContractEndpoint]] = field(
        default_factory=dict
    )
    pydantic_models: dict[str, PydanticModelInfo] = field(default_factory=dict)
    jsx_prop_slots: dict[str, str] = field(default_factory=dict)
    component_props: dict[str, ComponentPropSpec] = field(default_factory=dict)
    extra_client_endpoints: tuple[ContractEndpoint, ...] = ()
    boundary_violations: tuple[BoundaryViolation, ...] = ()
    db_contracts: tuple[DbContractRecord, ...] = field(default_factory=tuple)
    structured_types: dict[str, StructuredTypeInfo] = field(default_factory=dict)
    pydantic_models_by_key: dict[str, PydanticModelInfo] = field(default_factory=dict)
    component_props_by_key: dict[str, ComponentPropSpec] = field(default_factory=dict)
    structured_types_by_key: dict[str, StructuredTypeInfo] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    suppressed_client_sites: frozenset[tuple[str, int]] = frozenset()
    client_rewrite_evidence: dict[tuple[str, int, str, str], dict[str, object]] = field(
        default_factory=dict
    )
    traced_http_calls: tuple[TracedHttpCall, ...] = ()
    has_traced_http_calls: bool = False
    nextjs_edge_range: tuple[int, int] | None = None
    core_edge_end: int | None = None
    fastapi_edge_range: tuple[int, int] | None = None
    db_edge_range: tuple[int, int] | None = None
    unresolved_imports: dict[str, tuple[str, ...]] = field(default_factory=dict)
    reexport_importers: dict[str, tuple[str, ...]] = field(default_factory=dict)


def _resolve_relative_import(from_file: str, module_str: str) -> str | None:
    """Resolve a relative import (e.g. ``.user``) from a POSIX file path."""
    if not module_str.startswith("."):
        return module_str

    dots = len(module_str) - len(module_str.lstrip("."))
    remainder = module_str[dots:]
    pkg_parts = list(PurePosixPath(from_file).parts[:-1])
    ups = dots - 1
    if ups > len(pkg_parts):
        return None
    if ups > 0:
        pkg_parts = pkg_parts[:-ups]

    base = ".".join(pkg_parts)
    if remainder:
        return f"{base}.{remainder}" if base else remainder
    return base or None


def _language_family(file: str, file_facts: dict[str, FileFacts]) -> str:
    """Map a file to the coarse language family used for ordinary edges."""
    facts = file_facts.get(file)
    language = facts.language if facts is not None else language_for_file(file)
    return "python" if language == "python" else "typescript"


def _same_language(
    source_file: str,
    target_file: str,
    file_facts: dict[str, FileFacts],
) -> bool:
    """True when two files belong to the same ordinary-call language family."""
    return _language_family(source_file, file_facts) == _language_family(
        target_file, file_facts
    )


def _pick_qualified_entry(
    entries: list[tuple[str, str]],
    source_file: str | None,
    file_facts: dict[str, FileFacts] | None,
    *,
    exact_file: str | None = None,
) -> tuple[str, str] | None:
    """Pick the first qualified entry compatible with source_file and optional exact_file."""
    for entry in entries:
        if exact_file is not None and entry[1] != exact_file:
            continue
        if (
            source_file is None
            or file_facts is None
            or _same_language(source_file, entry[1], file_facts)
        ):
            return entry
    return None


def _build_indexes(
    file_facts: dict[str, FileFacts],
) -> tuple[
    dict[str, str],
    dict[str, list[tuple[str, str]]],
    dict[str, list[tuple[str, str]]],
]:
    """Build module_index, qualified_index, and bare_index from file facts.

    Supports standard ``src/`` layouts when ``src/__init__.py`` is absent by
    aliasing ``src.<pkg>`` module and symbol keys to ``<pkg>``.
    """
    module_index: dict[str, str] = {}
    qualified: dict[str, list[tuple[str, str]]] = {}
    bare: dict[str, list[tuple[str, str]]] = {}

    has_src_pkg = "src/__init__.py" in file_facts

    for posix_file, facts in sorted(file_facts.items()):
        mod_path = module_path_for_file(posix_file)
        module_index[mod_path] = posix_file
        strip_src = (
            facts.language == "python"
            and not has_src_pkg
            and posix_file.startswith("src/")
        )
        if strip_src and mod_path.startswith("src."):
            short_mod = mod_path[4:]
            if posix_file.endswith("/__init__.py") or short_mod not in module_index:
                module_index[short_mod] = posix_file

        for defn in facts.definitions:
            entry = (defn.qualified_name, defn.file)
            qualified.setdefault(defn.qualified_name, []).append(entry)
            if strip_src and defn.qualified_name.startswith("src."):
                qualified.setdefault(defn.qualified_name[4:], []).append(entry)
            bare.setdefault(defn.name, []).append(entry)

    return module_index, qualified, bare


def _module_export_names(
    target_file: str,
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
) -> dict[str, tuple[str, str]]:
    """Return all public top-level names exported by target_file for ``*`` imports."""
    facts = file_facts.get(target_file)
    if facts is None:
        return {}

    exports: dict[str, tuple[str, str]] = {}
    mod_prefix = module_path_for_file(target_file)

    for defn in facts.definitions:
        # Top-level module definitions only (qualified name is mod_prefix.name)
        if defn.qualified_name == f"{mod_prefix}.{defn.name}" and not defn.name.startswith("_"):
            exports[defn.name] = (defn.qualified_name, defn.file)

    for local_name, target_entry in import_map.get(target_file, {}).items():
        if not local_name.startswith("_"):
            exports.setdefault(local_name, target_entry)

    return exports


def _strip_jsonc(raw: str) -> str:
    """Strip // line comments, /* block comments */, and trailing commas from JSONC."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_str = False
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(raw[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] not in ("\r", "\n"):
                i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1

    # Remove trailing commas before closing brackets/braces outside strings.
    cleaned: list[str] = []
    text = "".join(out)
    in_str = False
    m = len(text)
    j = 0
    while j < m:
        ch = text[j]
        if in_str:
            cleaned.append(ch)
            if ch == "\\" and j + 1 < m:
                cleaned.append(text[j + 1])
                j += 2
                continue
            if ch == '"':
                in_str = False
            j += 1
            continue
        if ch == '"':
            in_str = True
            cleaned.append(ch)
            j += 1
            continue
        if ch == ",":
            k = j + 1
            while k < m and text[k] in " \t\r\n":
                k += 1
            if k < m and text[k] in ("}", "]"):
                j += 1
                continue
        cleaned.append(ch)
        j += 1
    return "".join(cleaned)


def _norm_posix_rel(base_dir: PurePosixPath | str, rel_spec: str) -> str | None:
    """Resolve a POSIX relative specifier without escaping repo_root."""
    base_str = base_dir if isinstance(base_dir, str) else base_dir.as_posix()
    parts = [p for p in base_str.split("/") if p not in ("", ".")]
    for seg in rel_spec.replace("\\", "/").split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(seg)
    return "/".join(parts) if parts else None


_TS_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".next",
    ".blastradius",
})
def iter_ts_config_files(
    repo_root: Path,
    *,
    known_files: Iterable[str] | None = None,
) -> list[Path]:
    """Return repo-contained tsconfig/jsconfig files in deterministic order.

    Includes root-level ``tsconfig.json``/``jsconfig.json`` as well as leaf
    configs such as ``tsconfig.app.json``, ``tsconfig.node.json``,
    ``jsconfig.app.json``, etc.
    """
    root_resolved = repo_root.resolve()
    found: list[Path] = []
    if known_files is not None:
        for rel in sorted(known_files):
            parts = rel.split("/")
            if any(d in _TS_SKIP_DIRS or d.endswith(".egg-info") for d in parts[:-1]):
                continue
            cfg_name = parts[-1]
            is_ts_config = (
                cfg_name == "tsconfig.json"
                or (cfg_name.startswith("tsconfig.") and cfg_name.endswith(".json"))
                or cfg_name == "jsconfig.json"
                or (cfg_name.startswith("jsconfig.") and cfg_name.endswith(".json"))
            )
            if not is_ts_config:
                continue
            cfg_path = root_resolved / rel
            try:
                resolved_cfg = cfg_path.resolve()
            except OSError:
                continue
            if resolved_cfg.is_relative_to(root_resolved) and cfg_path.is_file():
                found.append(cfg_path)
        return found
    for cur_dir, dirs, files in os.walk(root_resolved, followlinks=False):
        dirs[:] = [
            d
            for d in sorted(dirs)
            if d not in _TS_SKIP_DIRS and not d.endswith(".egg-info")
        ]
        for cfg_name in sorted(files):
            is_ts_config = (
                cfg_name == "tsconfig.json"
                or (cfg_name.startswith("tsconfig.") and cfg_name.endswith(".json"))
                or cfg_name == "jsconfig.json"
                or (cfg_name.startswith("jsconfig.") and cfg_name.endswith(".json"))
            )
            if not is_ts_config:
                continue
            cfg_path = Path(cur_dir) / cfg_name
            try:
                resolved_cfg = cfg_path.resolve()
            except OSError:
                continue
            if resolved_cfg.is_relative_to(root_resolved):
                found.append(cfg_path)
    found.sort(key=lambda p: p.relative_to(root_resolved).as_posix())
    return found


def _load_ts_path_config(
    repo_root: Path | None,
    *,
    known_files: Iterable[str] | None = None,
) -> list[tuple[str, str, dict[str, list[str]]]]:
    """Load (cfg_dir, base_url, paths) from root and subpackage tsconfig/jsconfig files."""
    if repo_root is None:
        return []
    root_resolved = repo_root.resolve()
    configs: list[tuple[str, str, dict[str, list[str]]]] = []
    for cfg_path in iter_ts_config_files(repo_root, known_files=known_files):
        try:
            resolved_cfg = cfg_path.resolve()
            if not resolved_cfg.is_relative_to(root_resolved):
                continue
            rel_dir = resolved_cfg.parent.relative_to(root_resolved).as_posix()
            cfg_dir = "" if rel_dir == "." else rel_dir
            data = json.loads(_strip_jsonc(resolved_cfg.read_text(encoding="utf-8-sig")))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(
                f"[blastradius] warning: cannot parse {cfg_path.name}: {exc}",
                file=sys.stderr,
            )
            continue
        if not isinstance(data, dict):
            continue
        opts = data.get("compilerOptions")
        if not isinstance(opts, dict):
            continue
        raw_base = str(opts.get("baseUrl", "")).strip().replace("\\", "/").strip("/")
        if raw_base == ".":
            raw_base = ""
        raw_paths = opts.get("paths")
        paths: dict[str, list[str]] = {}
        if isinstance(raw_paths, dict):
            for pat, targets in raw_paths.items():
                if isinstance(pat, str) and isinstance(targets, list):
                    paths[pat] = [str(t) for t in targets if isinstance(t, str)]
        configs.append((cfg_dir, raw_base, paths))

    configs.sort(key=lambda c: (-len(c[0]), 0 if (c[1] or c[2]) else 1, c[0]))
    return configs


def _is_ts_source(posix_file: str) -> bool:
    """True for TypeScript/JavaScript source paths (including .d.ts)."""
    return posix_file.endswith(TS_EXTENSIONS)


def _probe_ts_candidate(candidate: str, file_facts: Mapping[str, FileFacts]) -> str | None:
    """Probe exact, extension, .js->.ts ESM alias, and index barrel candidates."""
    norm = candidate.strip("/")
    if not norm:
        return None
    if norm in file_facts and _is_ts_source(norm):
        return norm
    for ext in _TS_PROBE_EXTS:
        if f"{norm}{ext}" in file_facts:
            return f"{norm}{ext}"
    # Handle TypeScript NodeNext/ESM `.js` specifiers resolving to `.ts`/`.tsx`.
    if norm.endswith((".js", ".jsx")):
        stem = norm.rsplit(".", 1)[0]
        for ts_ext in (".ts", ".tsx"):
            if f"{stem}{ts_ext}" in file_facts:
                return f"{stem}{ts_ext}"
    for idx_ext in (".ts", ".tsx", ".js", ".jsx"):
        idx_cand = f"{norm}/index{idx_ext}"
        if idx_cand in file_facts:
            return idx_cand
    return None


def _resolve_ts_module_file(
    from_file: str,
    specifier: str,
    file_facts: Mapping[str, FileFacts],
    ts_configs: list[tuple[str, str, dict[str, list[str]]]],
) -> str | None:
    """Resolve a TS/JS import specifier to a repository file path if statically known."""
    spec = specifier.strip().replace("\\", "/")
    if not spec:
        return None

    candidates: list[str] = []
    if spec.startswith("."):
        joined = _norm_posix_rel(from_file.rpartition("/")[0], spec)
        if joined is not None:
            candidates.append(joined)
    else:
        for cfg_dir, ts_base_url, ts_paths in ts_configs:
            if cfg_dir and not from_file.startswith(f"{cfg_dir}/"):
                continue
            full_base = "/".join(p for p in (cfg_dir, ts_base_url) if p)
            base_p = full_base or "."
            for pat, targets in ts_paths.items():
                if "*" in pat:
                    prefix, suffix = pat.split("*", 1)
                    if spec.startswith(prefix) and spec.endswith(suffix):
                        end_slice = len(spec) - len(suffix) if suffix else None
                        wildcard = spec[len(prefix) : end_slice]
                        for tgt in targets:
                            mapped = tgt.replace("*", wildcard).removeprefix("./")
                            norm_m = _norm_posix_rel(base_p, mapped)
                            if norm_m is not None:
                                candidates.append(norm_m)
                elif spec == pat:
                    for tgt in targets:
                        cleaned = tgt.removeprefix("./")
                        norm_m = _norm_posix_rel(base_p, cleaned)
                        if norm_m is not None:
                            candidates.append(norm_m)
            if full_base:
                norm_b = _norm_posix_rel(full_base, spec)
                if norm_b is not None:
                    candidates.append(norm_b)

    for cand in candidates:
        hit = _probe_ts_candidate(cand, file_facts)
        if hit is not None:
            return hit
    return None


def _init_ts_exports(
    file_facts: dict[str, FileFacts],
) -> dict[str, dict[str, tuple[str, str]]]:
    """Seed initial exported symbol maps for TS/JS files from definitions."""
    ts_exports: dict[str, dict[str, tuple[str, str]]] = {}
    for posix_file, facts in file_facts.items():
        if facts.language != "typescript":
            continue
        mod_prefix = module_path_for_file(posix_file)
        exp_map: dict[str, tuple[str, str]] = {}
        top_defs = {
            defn.name: (defn.qualified_name, defn.file)
            for defn in facts.definitions
            if defn.qualified_name == f"{mod_prefix}.{defn.name}"
        }
        exported_set = set(facts.exported_names)
        for name, entry in top_defs.items():
            if not exported_set or name in exported_set:
                exp_map[name] = entry
        if facts.default_export:
            if facts.default_export in top_defs:
                exp_map["default"] = top_defs[facts.default_export]
            elif facts.default_export == "default" and "default" in top_defs:
                exp_map["default"] = top_defs["default"]
        ts_exports[posix_file] = exp_map
    return ts_exports


def _resolve_ts_file_imports(
    posix_file: str,
    facts: FileFacts,
    import_map: dict[str, dict[str, tuple[str, str]]],
    ts_exports: dict[str, dict[str, tuple[str, str]]],
    reexport_aliases: dict[str, str],
    file_facts: dict[str, FileFacts],
    qualified_index: dict[str, list[tuple[str, str]]],
    ts_configs: list[tuple[str, str, dict[str, list[str]]]],
) -> None:
    """Resolve imports and re-exports for one TS/JS file in place."""
    file_map = import_map[posix_file]
    mod_prefix = module_path_for_file(posix_file)
    exp_map = ts_exports.setdefault(posix_file, {})

    # Resolve barrel re-exports (`export { x } from ...`, `export * from ...`).
    for reexp in facts.reexports:
        target_file = _resolve_ts_module_file(
            posix_file, reexp.module, file_facts, ts_configs
        )
        if target_file is None:
            continue
        target_mod = module_path_for_file(target_file)
        target_exps = ts_exports.get(target_file, {})
        for orig_name, alias in reexp.names:
            if orig_name == "*":
                if alias is not None:
                    if alias not in exp_map:
                        exp_map[alias] = (target_mod, target_file)
                    continue
                for k, v in target_exps.items():
                    if k != "default" and k not in exp_map:
                        exp_map[k] = v
                        alias_qn = f"{mod_prefix}.{k}"
                        if v[0] != alias_qn:
                            reexport_aliases[alias_qn] = v[0]
                continue
            exp_name = alias or orig_name
            if exp_name in exp_map:
                continue
            resolved_entry = target_exps.get(orig_name)
            if resolved_entry is None:
                resolved_entry = _pick_qualified_entry(
                    qualified_index.get(f"{target_mod}.{orig_name}", []),
                    posix_file,
                    file_facts,
                )
            if resolved_entry is not None:
                exp_map[exp_name] = resolved_entry
                alias_qn = f"{mod_prefix}.{exp_name}"
                if resolved_entry[0] != alias_qn:
                    reexport_aliases[alias_qn] = resolved_entry[0]

    # Resolve ES/CommonJS imports.
    for imp in facts.imports:
        target_file = _resolve_ts_module_file(
            posix_file, imp.module, file_facts, ts_configs
        )
        if target_file is None:
            continue
        target_mod = module_path_for_file(target_file)
        target_exps = ts_exports.get(target_file, {})
        for imported_name, alias in imp.names:
            local_name = alias or imported_name
            if local_name in file_map:
                # A default import may have bound provisionally to the target
                # module itself while its default export was unresolved.
                # Upgrade provisional barrel bindings once target resolves to a
                # concrete declaration across arbitrarily deep default-export chains.
                existing_entry = file_map[local_name]
                new_default = target_exps.get("default")
                is_provisional = (
                    existing_entry[0] == module_path_for_file(existing_entry[1])
                )
                is_new_concrete = (
                    new_default is not None
                    and new_default[0] != module_path_for_file(new_default[1])
                )
                if not (
                    imported_name == "default"
                    and is_provisional
                    and is_new_concrete
                    and new_default != existing_entry
                ):
                    continue
            if imported_name == "*" and alias:
                file_map[alias] = (target_mod, target_file)
                continue
            resolved_entry = target_exps.get(imported_name)
            if (
                imported_name == "default"
                and resolved_entry is not None
                and resolved_entry[0] == module_path_for_file(resolved_entry[1])
            ):
                # Do not chase a provisional barrel hop until it resolves concretely.
                resolved_entry = None
            if resolved_entry is None and imported_name != "default":
                resolved_entry = _pick_qualified_entry(
                    qualified_index.get(f"{target_mod}.{imported_name}", []),
                    posix_file,
                    file_facts,
                )
            if resolved_entry is None and imported_name == "default":
                resolved_entry = (target_mod, target_file)
            if resolved_entry is not None:
                file_map[local_name] = resolved_entry

    # Resolve `export default Identifier;` when identifier was imported.
    # Runs after the import loop so ``file_map`` is populated; when a barrel
    # re-exports an imported default, its ``default`` export becomes concrete
    # and the work queue requeues dependent importers to swap any provisional
    # module binding for the concrete declaration.
    if facts.default_export and facts.default_export in file_map:
        candidate_default = file_map[facts.default_export]
        existing_default = exp_map.get("default")
        if existing_default is None or (
            existing_default[0] == module_path_for_file(existing_default[1])
            and candidate_default != existing_default
        ):
            exp_map["default"] = candidate_default


def _resolve_python_file_imports(
    posix_file: str,
    facts: FileFacts,
    import_map: dict[str, dict[str, tuple[str, str]]],
    reexport_aliases: dict[str, str],
    file_facts: dict[str, FileFacts],
    module_index: dict[str, str],
    qualified_index: dict[str, list[tuple[str, str]]],
    has_src_pkg: bool,
    contexts: dict[str, PythonExecutionContext] | None = None,
    module_cache: dict[tuple[str, str, tuple[str, ...], str], str | None] | None = None,
) -> None:
    """Resolve imports and package re-exports for one Python file in place."""
    file_map = import_map[posix_file]
    mod_prefix = module_path_for_file(posix_file)
    alt_mod_prefix = (
        mod_prefix[4:]
        if (
            not has_src_pkg
            and posix_file.startswith("src/")
            and mod_prefix.startswith("src.")
        )
        else mod_prefix
    )
    context = context_for_file(posix_file, contexts or {})

    def _module_file(mod_name: str) -> str | None:
        """Resolve a module via context-scoped roots, then the global index."""
        if module_cache is None:
            return _resolve_module_in_context(context, mod_name, file_facts, module_index)
        key = (context.context_id, context.scope_dir, context.search_roots, mod_name)
        if key not in module_cache:
            module_cache[key] = _resolve_module_in_context(
                context, mod_name, file_facts, module_index
            )
        return module_cache[key]

    for imp in facts.imports:
        if not imp.is_from:
            for mod_name, alias in imp.names:
                local_name = alias or mod_name.split(".")[0]
                target_mod = (
                    mod_name if mod_name in module_index else mod_name.split(".")[0]
                )
                target_file = _module_file(target_mod)
                if (
                    target_file is not None
                    and _same_language(posix_file, target_file, file_facts)
                    and local_name not in file_map
                ):
                    file_map[local_name] = (target_mod, target_file)
            continue

        resolved_module = _resolve_relative_import(posix_file, imp.module)
        if resolved_module is None:
            continue

        for imported_name, alias in imp.names:
            if imported_name == "*":
                target_file = _module_file(resolved_module)
                if (
                    target_file is None
                    or not _same_language(posix_file, target_file, file_facts)
                ):
                    continue
                for exp_name, exp_entry in _module_export_names(
                    target_file, file_facts, import_map
                ).items():
                    if not _same_language(posix_file, exp_entry[1], file_facts):
                        continue
                    if exp_name not in file_map:
                        file_map[exp_name] = exp_entry
                        if posix_file.endswith("__init__.py"):
                            for mp in {mod_prefix, alt_mod_prefix}:
                                alias_qn = f"{mp}.{exp_name}"
                                if exp_entry[0] != alias_qn:
                                    reexport_aliases[alias_qn] = exp_entry[0]
                continue

            local_name = alias or imported_name
            if local_name in file_map:
                continue

            target_file = _module_file(resolved_module)
            if target_file is None:
                continue
            target_mod = module_path_for_file(target_file)
            candidate_qn = f"{target_mod}.{imported_name}"
            resolved_entry = _pick_qualified_entry(
                qualified_index.get(candidate_qn, []),
                posix_file,
                file_facts,
                exact_file=target_file,
            )
            if resolved_entry is None:
                if _same_language(posix_file, target_file, file_facts):
                    resolved_entry = import_map.get(target_file, {}).get(imported_name)
            if resolved_entry is None:
                module_file = module_index.get(candidate_qn)
                if (
                    module_file is not None
                    and _same_language(posix_file, module_file, file_facts)
                ):
                    resolved_entry = (candidate_qn, module_file)

            if resolved_entry is not None:
                file_map[local_name] = resolved_entry
                if posix_file.endswith("__init__.py"):
                    for mp in {mod_prefix, alt_mod_prefix}:
                        alias_qn = f"{mp}.{local_name}"
                        if resolved_entry[0] != alias_qn:
                            reexport_aliases[alias_qn] = resolved_entry[0]


def _build_reverse_importers(
    file_facts: dict[str, FileFacts],
    module_index: dict[str, str],
    ts_configs: list[tuple[str, str, dict[str, list[str]]]],
    contexts: dict[str, PythonExecutionContext] | None = None,
    module_cache: dict[tuple[str, str, tuple[str, ...], str], str | None] | None = None,
) -> dict[str, set[str]]:
    """Map each file to the files that import or re-export from it."""
    dependents: dict[str, set[str]] = {f: set() for f in file_facts}
    contexts = contexts or {}
    for posix_file, facts in sorted(file_facts.items()):
        targets: set[str] = set()
        if facts.language == "typescript":
            for imp in [*facts.imports, *facts.reexports]:
                target = _resolve_ts_module_file(
                    posix_file, imp.module, file_facts, ts_configs
                )
                if target is not None:
                    targets.add(target)
        else:
            for imp in facts.imports:
                if imp.is_from:
                    resolved_module = _resolve_relative_import(posix_file, imp.module)
                    context = contexts.get(posix_file)
                    target = (
                        _resolve_module_cached(
                            context, resolved_module, file_facts, module_index, module_cache
                        )
                        if resolved_module and context is not None
                        else module_index.get(resolved_module) if resolved_module else None
                    )
                    if target is not None:
                        targets.add(target)
                    continue
                for mod_name, _alias in imp.names:
                    target_mod = (
                        mod_name if mod_name in module_index else mod_name.split(".")[0]
                    )
                    context = contexts.get(posix_file)
                    target = (
                        _resolve_module_cached(
                            context, target_mod, file_facts, module_index, module_cache
                        )
                        if context is not None else module_index.get(target_mod)
                    )
                    if target is not None:
                        targets.add(target)
        for target in targets:
            if target != posix_file and target in dependents:
                dependents[target].add(posix_file)
    return dependents


def _resolve_module_cached(
    context: PythonExecutionContext | None,
    module_dotted: str | None,
    file_facts: dict[str, FileFacts],
    module_index: dict[str, str],
    module_cache: dict[tuple[str, str, tuple[str, ...], str], str | None] | None,
) -> str | None:
    """Resolve a module with operation-local reuse when available."""
    if module_dotted is None:
        return None
    if context is None or module_cache is None:
        return (
            _resolve_module_in_context(context, module_dotted, file_facts, module_index)
            if context is not None else module_index.get(module_dotted)
        )
    key = (context.context_id, context.scope_dir, context.search_roots, module_dotted)
    if key not in module_cache:
        module_cache[key] = _resolve_module_in_context(
            context, module_dotted, file_facts, module_index
        )
    return module_cache[key]


def _build_import_map(
    file_facts: dict[str, FileFacts],
    module_index: dict[str, str],
    qualified_index: dict[str, list[tuple[str, str]]],
    repo_root: Path | None = None,
    contexts: dict[str, PythonExecutionContext] | None = None,
    ts_configs: list[tuple[str, str, dict[str, list[str]]]] | None = None,
) -> tuple[dict[str, dict[str, tuple[str, str]]], dict[str, str], list[str]]:
    """Resolve Python and TS/JS imports & re-exports with a deterministic work queue.

    Returns ``(import_map, reexport_aliases, warnings)``.
    """
    import_map: dict[str, dict[str, tuple[str, str]]] = {f: {} for f in file_facts}
    reexport_aliases: dict[str, str] = {}
    has_src_pkg = "src/__init__.py" in file_facts
    if ts_configs is None:
        ts_configs = _load_ts_path_config(repo_root)
    ts_exports = _init_ts_exports(file_facts)
    contexts = contexts or {}
    module_cache: dict[tuple[str, str, tuple[str, ...], str], str | None] = {}
    dependents = _build_reverse_importers(
        file_facts, module_index, ts_configs, contexts, module_cache
    )

    queue: deque[str] = deque(sorted(file_facts))
    queued: set[str] = set(queue)
    work_cap = max(100, len(file_facts) * 20)
    warnings: list[str] = []
    steps = 0

    while queue:
        if steps >= work_cap:
            warnings.append(
                "import resolution work cap reached; some re-export chains may be incomplete"
            )
            break
        posix_file = queue.popleft()
        queued.discard(posix_file)
        steps += 1
        facts = file_facts[posix_file]
        before_map = dict(import_map[posix_file])
        before_exports = dict(ts_exports.get(posix_file, {}))

        if facts.language == "typescript":
            _resolve_ts_file_imports(
                posix_file,
                facts,
                import_map,
                ts_exports,
                reexport_aliases,
                file_facts,
                qualified_index,
                ts_configs,
            )
        else:
            _resolve_python_file_imports(
                posix_file,
                facts,
                import_map,
                reexport_aliases,
                file_facts,
                module_index,
                qualified_index,
                has_src_pkg,
                contexts,
                module_cache,
            )

        map_changed = import_map[posix_file] != before_map
        exports_changed = ts_exports.get(posix_file, {}) != before_exports
        if not map_changed and not exports_changed:
            continue
        for dependent in sorted(dependents.get(posix_file, ())):
            if dependent not in queued:
                queue.append(dependent)
                queued.add(dependent)
        if map_changed and posix_file not in queued:
            queue.append(posix_file)
            queued.add(posix_file)

    return import_map, reexport_aliases, warnings


def _resolve_symbol_ref(
    name: str,
    file_imports: dict[str, tuple[str, str]],
    qualified_index: dict[str, list[tuple[str, str]]],
    reexport_aliases: dict[str, str],
    module_index: dict[str, str],
    module_prefix: str,
    source_file: str | None = None,
    file_facts: dict[str, FileFacts] | None = None,
) -> tuple[str, str, str] | None:
    """Resolve a simple or dotted name via file imports, qualified names, or module defs."""
    if "." not in name:
        if name in file_imports:
            qn, f = file_imports[name]
            if (
                source_file is None
                or file_facts is None
                or _same_language(source_file, f, file_facts)
            ):
                return (qn, f, "direct")
            return None
        local_entry = _pick_qualified_entry(
            qualified_index.get(f"{module_prefix}.{name}", []),
            source_file,
            file_facts,
            exact_file=source_file,
        )
        if local_entry is not None:
            return (local_entry[0], local_entry[1], "direct")
        global_entry = _pick_qualified_entry(
            qualified_index.get(name, []),
            source_file,
            file_facts,
        )
        if global_entry is not None:
            return (global_entry[0], global_entry[1], "direct")
        return None

    parts = name.split(".")
    head, tail = parts[0], ".".join(parts[1:])
    if head in file_imports:
        head_qn, head_file = file_imports[head]
        if (
            source_file is not None
            and file_facts is not None
            and not _same_language(source_file, head_file, file_facts)
        ):
            return None
        candidate = f"{head_qn}.{tail}"
        canonical = reexport_aliases.get(candidate, candidate)
        canonical_entry = _pick_qualified_entry(
            qualified_index.get(canonical, []),
            source_file,
            file_facts,
        )
        if canonical_entry is not None:
            return (canonical_entry[0], canonical_entry[1], "direct")
        module_file = module_index.get(candidate)
        if (
            module_file is not None
            and (
                source_file is None
                or file_facts is None
                or _same_language(source_file, module_file, file_facts)
            )
        ):
            return (candidate, module_file, "direct")

    canonical_full = reexport_aliases.get(name, name)
    canonical_entry = _pick_qualified_entry(
        qualified_index.get(canonical_full, []),
        source_file,
        file_facts,
    )
    if canonical_entry is not None:
        return (canonical_entry[0], canonical_entry[1], "direct")

    local_entry = _pick_qualified_entry(
        qualified_index.get(f"{module_prefix}.{name}", []),
        source_file,
        file_facts,
        exact_file=source_file,
    )
    if local_entry is not None:
        return (local_entry[0], local_entry[1], "direct")

    return None


def _resolve_super_call(
    class_qn: str,
    method_name: str,
    class_bases: dict[str, list[str]],
    class_imports: dict[str, dict[str, tuple[str, str]]],
    class_files: dict[str, str],
    qualified_index: dict[str, list[tuple[str, str]]],
    reexport_aliases: dict[str, str],
    module_index: dict[str, str],
    source_file: str | None = None,
    file_facts: dict[str, FileFacts] | None = None,
) -> tuple[str, str, str] | None:
    """Resolve ``super().method()`` on statically known base classes of class_qn."""
    c_file = class_files.get(class_qn, "")
    c_mod = module_path_for_file(c_file) if c_file else ""
    c_imports = class_imports.get(c_file, {})
    for base in class_bases.get(class_qn, []):
        resolved_base = _resolve_symbol_ref(
            base,
            c_imports,
            qualified_index,
            reexport_aliases,
            module_index,
            c_mod,
            source_file,
            file_facts,
        )
        if resolved_base is None:
            continue
        found = _resolve_method_on_class(
            resolved_base[0],
            method_name,
            class_bases,
            class_imports,
            class_files,
            qualified_index,
            reexport_aliases,
            module_index,
            source_file=source_file,
            file_facts=file_facts,
        )
        if found is not None:
            return (found[0], found[1], "direct")
    return None


def _resolve_method_on_class(
    class_qn: str,
    method_name: str,
    class_bases: dict[str, list[str]],
    class_imports: dict[str, dict[str, tuple[str, str]]],
    class_files: dict[str, str],
    qualified_index: dict[str, list[tuple[str, str]]],
    reexport_aliases: dict[str, str],
    module_index: dict[str, str],
    visited: set[str] | None = None,
    source_file: str | None = None,
    file_facts: dict[str, FileFacts] | None = None,
) -> tuple[str, str, str] | None:
    """Resolve method_name on class_qn or its statically resolved base classes."""
    if visited is None:
        visited = set()
    if class_qn in visited:
        return None
    visited.add(class_qn)

    direct_entry = _pick_qualified_entry(
        qualified_index.get(f"{class_qn}.{method_name}", []),
        source_file,
        file_facts,
    )
    if direct_entry is not None:
        return (direct_entry[0], direct_entry[1], "direct")

    bases = class_bases.get(class_qn, [])
    c_file = class_files.get(class_qn, "")
    c_mod = module_path_for_file(c_file) if c_file else ""
    c_imports = class_imports.get(c_file, {})

    for base in bases:
        resolved_base = _resolve_symbol_ref(
            base,
            c_imports,
            qualified_index,
            reexport_aliases,
            module_index,
            c_mod,
            source_file,
            file_facts,
        )
        if resolved_base is None:
            continue
        base_qn = resolved_base[0]
        inherited = _resolve_method_on_class(
            base_qn,
            method_name,
            class_bases,
            class_imports,
            class_files,
            qualified_index,
            reexport_aliases,
            module_index,
            visited,
            source_file,
            file_facts,
        )
        if inherited is not None:
            return (inherited[0], inherited[1], "via-import")

    return None


def _enclosing_class_qname(
    enclosing_scope: str,
    facts: FileFacts,
    module_prefix: str,
) -> str | None:
    """Return the innermost enclosing class qualified name for a scope, if any."""
    if not enclosing_scope:
        return None
    parts = enclosing_scope.split(".")
    class_names = {d.name: d.qualified_name for d in facts.definitions if d.kind == "class"}
    for part in reversed(parts):
        if part in class_names:
            prefixed = f"{module_prefix}.{part}"
            return prefixed if prefixed == class_names[part] else class_names[part]
    return None


def _build_qualified_suffix_index(
    qualified_index: dict[str, list[tuple[str, str]]],
) -> dict[str, list[str]]:
    """Map trailing 1..4 dotted segments of qualified names to matching keys."""
    suffix_qns: dict[str, list[str]] = {}
    for qn in qualified_index:
        idx = len(qn)
        for _depth in range(4):
            dot = qn.rfind(".", 0, idx)
            if dot < 0:
                break
            idx = dot
            suffix_qns.setdefault(qn[dot + 1 :], []).append(qn)
    return suffix_qns


def _lookup_string_ref_targets(
    str_val: str,
    qualified_index: dict[str, list[tuple[str, str]]],
    suffix_qns: dict[str, list[str]],
) -> list[tuple[str, str]]:
    """Exact-equivalent O(1) lookup for dotted suffix string_refs."""
    suffix = f".{str_val}"
    dots = str_val.count(".")
    if dots <= 3:
        return [
            entry
            for qn in suffix_qns.get(str_val, ())
            for entry in qualified_index[qn]
        ]
    idx = len(str_val)
    for _ in range(4):
        idx = str_val.rfind(".", 0, idx)
        if idx < 0:
            break
    tail4 = str_val[idx + 1 :] if idx >= 0 else str_val
    return [
        entry
        for qn in suffix_qns.get(tail4, ())
        if qn.endswith(suffix)
        for entry in qualified_index[qn]
    ]


def _resolve_core_edges_for_files(
    file_facts: dict[str, FileFacts],
    emit_files: set[str] | None,
    *,
    module_index: dict[str, str],
    qualified_index: dict[str, list[tuple[str, str]]],
    qualified_suffix_index: dict[str, list[str]],
    candidate_targets: dict[str, list[tuple[str, str]]],
    import_map: dict[str, dict[str, tuple[str, str]]],
    reexport_aliases: dict[str, str],
    class_bases: dict[str, list[str]],
    class_files: dict[str, str],
    ts_configs: list[Any],
    restrict_call_sources: set[str] | None = None,
) -> list[ResolvedEdge]:
    """Emit import, re-export, inheritance, type_ref, call, and string_ref edges."""
    edges: list[ResolvedEdge] = []
    for posix_file, facts in sorted(file_facts.items()):
        if emit_files is not None and posix_file not in emit_files:
            continue
        module_prefix = module_path_for_file(posix_file)
        file_imports = import_map.get(posix_file, {})
        builtin_set = _JS_BUILTIN_NAMES if facts.language == "typescript" else _BUILTIN_NAMES

        def emit_call(
            resolved: tuple[str, str, str] | None,
            fallback_name: str,
            call_obj: CallSite,
            *,
            _posix_file: str = posix_file,
            _module_prefix: str = module_prefix,
        ) -> None:
            src_qn = (
                f"{_module_prefix}.{call_obj.enclosing_function}"
                if call_obj.enclosing_function
                else _module_prefix
            )
            if resolved is None:
                group = f"{_language_family(_posix_file, file_facts)}:{fallback_name}"
                if candidate_targets.get(group):
                    edges.append(ResolvedEdge(
                        source_file=_posix_file, source_name=src_qn,
                        source_line=call_obj.line, target_file="", target_name="",
                        edge_type="call", confidence="name-match-only",
                        snippet=call_obj.snippet, candidate_group=group,
                    ))
                return

            edges.append(
                ResolvedEdge(
                    source_file=_posix_file,
                    source_name=src_qn,
                    source_line=call_obj.line,
                    target_file=resolved[1],
                    target_name=resolved[0],
                    edge_type="call",
                    confidence=resolved[2],
                    snippet=call_obj.snippet,
                )
            )
            if resolved[0] in class_bases:
                ctor_name = (
                    "constructor" if resolved[1].endswith(TS_EXTENSIONS) else "__init__"
                )
                init_target = _resolve_method_on_class(
                    resolved[0],
                    ctor_name,
                    class_bases,
                    import_map,
                    class_files,
                    qualified_index,
                    reexport_aliases,
                    module_index,
                    source_file=_posix_file,
                    file_facts=file_facts,
                )
                if init_target is not None:
                    init_conf = resolved[2] if init_target[2] == "direct" else init_target[2]
                    edges.append(
                        ResolvedEdge(
                            source_file=_posix_file,
                            source_name=src_qn,
                            source_line=call_obj.line,
                            target_file=init_target[1],
                            target_name=init_target[0],
                            edge_type="call",
                            confidence=init_conf,
                            snippet=call_obj.snippet,
                        )
                    )

        # 1. Import and barrel re-export edges (from module node to imported symbol/module)
        for imp in facts.imports:
            if not imp.names and facts.language == "typescript":
                tgt_file = _resolve_ts_module_file(
                    posix_file, imp.module, file_facts, ts_configs
                )
                if tgt_file is not None:
                    edges.append(
                        ResolvedEdge(
                            source_file=posix_file,
                            source_name=module_prefix,
                            source_line=imp.line,
                            target_file=tgt_file,
                            target_name=module_path_for_file(tgt_file),
                            edge_type="import",
                            confidence="direct",
                        )
                    )
                continue
            for imported_name, alias in imp.names:
                fallback_mod = imported_name if imp.is_from else imported_name.split(".")[0]
                local_name = alias or fallback_mod
                if local_name in file_imports:
                    tgt_qn, tgt_file = file_imports[local_name]
                    edges.append(
                        ResolvedEdge(
                            source_file=posix_file,
                            source_name=module_prefix,
                            source_line=imp.line,
                            target_file=tgt_file,
                            target_name=tgt_qn,
                            edge_type="import",
                            confidence="direct",
                        )
                    )

        for reexp in facts.reexports:
            tgt_file = _resolve_ts_module_file(
                posix_file, reexp.module, file_facts, ts_configs
            )
            if tgt_file is None:
                continue
            tgt_mod = module_path_for_file(tgt_file)
            for orig_name, alias in reexp.names:
                exp_key = alias or orig_name
                if orig_name == "*":
                    edges.append(
                        ResolvedEdge(
                            source_file=posix_file,
                            source_name=module_prefix,
                            source_line=reexp.line,
                            target_file=tgt_file,
                            target_name=tgt_mod,
                            edge_type="import",
                            confidence="direct",
                        )
                    )
                else:
                    alias_qn = f"{module_prefix}.{exp_key}"
                    canonical = reexport_aliases.get(alias_qn, f"{tgt_mod}.{orig_name}")
                    tgt_entry = qualified_index.get(canonical, [(canonical, tgt_file)])[0]
                    edges.append(
                        ResolvedEdge(
                            source_file=posix_file,
                            source_name=module_prefix,
                            source_line=reexp.line,
                            target_file=tgt_entry[1],
                            target_name=tgt_entry[0],
                            edge_type="import",
                            confidence="direct",
                        )
                    )

        # 2. Inheritance edges & decorator dependency edges
        if restrict_call_sources is not None and posix_file not in restrict_call_sources:
            continue
        for defn in facts.definitions:
            if defn.kind in ("class", "interface"):
                for base in defn.base_classes:
                    target = _resolve_symbol_ref(
                        base,
                        file_imports,
                        qualified_index,
                        reexport_aliases,
                        module_index,
                        module_prefix,
                        source_file=posix_file,
                        file_facts=file_facts,
                    )
                    if target is not None:
                        edges.append(
                            ResolvedEdge(
                                source_file=posix_file,
                                source_name=defn.qualified_name,
                                source_line=defn.line_start,
                                target_file=target[1],
                                target_name=target[0],
                                edge_type="inheritance",
                                confidence=target[2],
                            )
                        )
            for dec_name in defn.decorators:
                target = _resolve_symbol_ref(
                    dec_name,
                    file_imports,
                    qualified_index,
                    reexport_aliases,
                    module_index,
                    module_prefix,
                    source_file=posix_file,
                    file_facts=file_facts,
                )
                if target is not None:
                    edges.append(
                        ResolvedEdge(
                            source_file=posix_file,
                            source_name=defn.qualified_name,
                            source_line=defn.line_start,
                            target_file=target[1],
                            target_name=target[0],
                            edge_type="type_ref",
                            confidence=target[2],
                        )
                    )

        # 3. Type annotation references
        for tref in facts.type_refs:
            source_qn = (
                f"{module_prefix}.{tref.enclosing_function}"
                if tref.enclosing_function
                else module_prefix
            )
            target = _resolve_symbol_ref(
                tref.raw_name,
                file_imports,
                qualified_index,
                reexport_aliases,
                module_index,
                module_prefix,
                source_file=posix_file,
                file_facts=file_facts,
            )
            if target is not None:
                edges.append(
                    ResolvedEdge(
                        source_file=posix_file,
                        source_name=source_qn,
                        source_line=tref.line,
                        target_file=target[1],
                        target_name=target[0],
                        edge_type="type_ref",
                        confidence=target[2],
                        snippet=tref.snippet,
                    )
                )

        # 4. Call sites (including decorator calls)
        for call in facts.calls:
            raw = call.raw_name

            # 4a. super().method(), super.method(), self.method(), and this.method()
            if raw.startswith("super().") or raw.startswith("super."):
                method_name = raw.split(".", 1)[1]
                class_qn = _enclosing_class_qname(call.enclosing_function, facts, module_prefix)
                resolved = (
                    _resolve_super_call(
                        class_qn,
                        method_name,
                        class_bases,
                        import_map,
                        class_files,
                        qualified_index,
                        reexport_aliases,
                        module_index,
                        source_file=posix_file,
                        file_facts=file_facts,
                    )
                    if class_qn
                    else None
                )
                emit_call(resolved, method_name, call)
                continue

            if raw.startswith("self.") or raw.startswith("this."):
                method_name = raw.split(".", 1)[1]
                class_qn = _enclosing_class_qname(call.enclosing_function, facts, module_prefix)
                resolved = (
                    _resolve_method_on_class(
                        class_qn,
                        method_name,
                        class_bases,
                        import_map,
                        class_files,
                        qualified_index,
                        reexport_aliases,
                        module_index,
                        source_file=posix_file,
                        file_facts=file_facts,
                    )
                    if class_qn
                    else None
                )
                emit_call(resolved, method_name, call)
                continue

            # 4b. Dotted call: obj.method() or mod.func()
            if "." in raw:
                resolved = None
                if not call.locally_shadowed:
                    resolved = _resolve_symbol_ref(
                        raw,
                        file_imports,
                        qualified_index,
                        reexport_aliases,
                        module_index,
                        module_prefix,
                        source_file=posix_file,
                        file_facts=file_facts,
                    )
                if resolved is None and call.receiver_type:
                    recv = _resolve_symbol_ref(
                        call.receiver_type,
                        file_imports,
                        qualified_index,
                        reexport_aliases,
                        module_index,
                        module_prefix,
                        source_file=posix_file,
                        file_facts=file_facts,
                    )
                    if recv is not None:
                        method_name = raw.split(".", 1)[1]
                        if "." not in method_name:
                            resolved = _resolve_method_on_class(
                                recv[0],
                                method_name,
                                class_bases,
                                import_map,
                                class_files,
                                qualified_index,
                                reexport_aliases,
                                module_index,
                                source_file=posix_file,
                                file_facts=file_facts,
                            )
                emit_call(resolved, raw.rsplit(".", 1)[-1], call)
                continue

            # 4c. Simple bare call
            resolved = None
            if not call.locally_shadowed:
                resolved = _resolve_symbol_ref(
                    raw,
                    file_imports,
                    qualified_index,
                    reexport_aliases,
                    module_index,
                    module_prefix,
                    source_file=posix_file,
                    file_facts=file_facts,
                )
            if resolved is not None or raw not in builtin_set:
                emit_call(resolved, raw, call)

        # 5. Dotted string literal refs (e.g. mock.patch("pkg.mod.func")) -> name-match-only
        for str_val, str_line, enclosing in facts.string_refs:
            canonical = reexport_aliases.get(str_val, str_val)
            matched_targets = qualified_index.get(canonical, [])
            if not matched_targets:
                matched_targets = _lookup_string_ref_targets(
                    str_val, qualified_index, qualified_suffix_index
                )
            source_qn = f"{module_prefix}.{enclosing}" if enclosing else module_prefix
            for tgt_qn, tgt_file in matched_targets:
                if not _same_language(posix_file, tgt_file, file_facts):
                    continue
                edges.append(
                    ResolvedEdge(
                        source_file=posix_file,
                        source_name=source_qn,
                        source_line=str_line,
                        target_file=tgt_file,
                        target_name=tgt_qn,
                        edge_type="call",
                        confidence="name-match-only",
                    )
                )
    return edges


def resolve_references(
    file_facts: dict[str, FileFacts],
    repo_root: Path | None = None,
    *,
    restrict_call_sources: set[str] | None = None,
    reuse_nextjs: ResolutionResult | None = None,
    source_overrides: dict[str, bytes] | None = None,
) -> ResolutionResult:
    """Resolve imports, calls, type annotations, and inheritance across a repo.

    ``restrict_call_sources`` keeps full import/route/contract resolution but only
    emits call, inheritance, and string-reference edges from the given files. It
    is used for pre-edit baselines on small diffs, where every other file's
    ordinary edges are already known from the current resolution.
    ``reuse_nextjs`` keeps the exact Next.js domain result for Python-only edits.
    """
    from blastradius.extractors.db_resolver import resolve_db_contracts
    from blastradius.extractors.fastapi_resolver import resolve_fastapi_pydantic
    from blastradius.extractors.nextjs_resolver import NextJsResolution, resolve_nextjs_react

    module_index, qualified_index, bare_index = _build_indexes(file_facts)
    qualified_suffix_index = _build_qualified_suffix_index(qualified_index)
    candidate_targets: dict[str, list[tuple[str, str]]] = {}
    for name, entries in bare_index.items():
        for qname, file in entries:
            group = f"{_language_family(file, file_facts)}:{name}"
            candidate_targets.setdefault(group, []).append((qname, file))
    contexts = build_contexts(repo_root, file_facts) if repo_root is not None else {}
    ts_configs = _load_ts_path_config(repo_root)
    import_map, reexport_aliases, resolution_warnings = _build_import_map(
        file_facts,
        module_index,
        qualified_index,
        repo_root=repo_root,
        contexts=contexts,
        ts_configs=ts_configs,
    )
    unres_acc: dict[str, set[str]] = {}
    stdlib_names: frozenset[str] = getattr(sys, "stdlib_module_names", frozenset())
    for pf, ffacts in file_facts.items():
        imap = import_map.get(pf, {})
        for imp in ffacts.imports:
            mod_top = imp.module.split(".", 1)[0]
            if mod_top in stdlib_names:
                continue
            mod_tail = imp.module.rsplit(".", 1)[-1].rsplit("/", 1)[-1]
            for nm, al in imp.names:
                if (al or nm) not in imap:
                    unres_acc.setdefault(nm, set()).add(pf)
                    if mod_tail:
                        unres_acc.setdefault(mod_tail, set()).add(pf)
    unresolved_imports = {
        k: tuple(sorted(v))
        for k, v in unres_acc.items()
        if len(v) <= 50
    }
    from blastradius.incremental_helpers import collect_reexport_importers

    reexport_importers = collect_reexport_importers(
        file_facts, import_map, module_index, ts_configs=ts_configs
    )
    for ctx in contexts.values():
        resolution_warnings.extend(ctx.warnings)
    resolution_warnings = list(dict.fromkeys(resolution_warnings))

    # Pre-compute class metadata for inheritance and method lookup.
    class_bases: dict[str, list[str]] = {}
    class_files: dict[str, str] = {}
    for facts in (file_facts[k] for k in sorted(file_facts)):
        for defn in facts.definitions:
            if defn.kind in ("class", "interface"):
                class_bases[defn.qualified_name] = defn.base_classes
                class_files[defn.qualified_name] = defn.file

    edges = _resolve_core_edges_for_files(
        file_facts,
        None,
        module_index=module_index,
        qualified_index=qualified_index,
        qualified_suffix_index=qualified_suffix_index,
        candidate_targets=candidate_targets,
        import_map=import_map,
        reexport_aliases=reexport_aliases,
        class_bases=class_bases,
        class_files=class_files,
        ts_configs=ts_configs,
        restrict_call_sources=restrict_call_sources,
    )
    core_edge_end = len(edges)
    fp_res = resolve_fastapi_pydantic(
        file_facts=file_facts,
        import_map=import_map,
        module_index=module_index,
        class_bases=class_bases,
        resolve_symbol=lambda expr, f: _resolve_symbol_ref(
            expr,
            import_map.get(f, {}),
            qualified_index,
            reexport_aliases,
            module_index,
            module_path_for_file(f),
            source_file=f,
            file_facts=file_facts,
        ),
        resolve_rel_mod=_resolve_relative_import,
        resolve_module=lambda f, mod_name: _resolve_module_in_context(
            context_for_file(f, contexts), mod_name, file_facts, module_index
        ),
    )
    fp_start = len(edges)
    edges.extend(fp_res.edges)
    fastapi_edge_range = (fp_start, len(edges))
    resolution_warnings.extend(fp_res.warnings)

    if reuse_nextjs is not None and reuse_nextjs.nextjs_edge_range is not None:
        nj_res = NextJsResolution(
            edges=tuple(reuse_nextjs.edges[slice(*reuse_nextjs.nextjs_edge_range)]),
            jsx_prop_slots=reuse_nextjs.jsx_prop_slots,
            component_props=reuse_nextjs.component_props,
            extra_client_endpoints=reuse_nextjs.extra_client_endpoints,
            boundary_violations=reuse_nextjs.boundary_violations,
            component_props_by_file={
                (file, spec.component_symbol): spec
                for file, facts in file_facts.items() for spec in facts.component_props
            },
            suppressed_client_sites=reuse_nextjs.suppressed_client_sites,
            client_rewrite_evidence=reuse_nextjs.client_rewrite_evidence,
            traced_http_calls=reuse_nextjs.traced_http_calls,
        )
    else:
        ts_mod_cache: dict[tuple[str, str], str | None] = {}

        def _cached_ts_file(
            f: str,
            spec: str,
            _cache: dict[tuple[str, str], str | None] = ts_mod_cache,
        ) -> str | None:
            key = (f, spec)
            if key not in _cache:
                _cache[key] = _resolve_ts_module_file(f, spec, file_facts, ts_configs)
            return _cache[key]

        nj_res = resolve_nextjs_react(
            file_facts=file_facts,
            import_map=import_map,
            resolve_symbol=lambda expr, f: _resolve_symbol_ref(
                expr,
                import_map.get(f, {}),
                qualified_index,
                reexport_aliases,
                module_index,
                module_path_for_file(f),
                source_file=f,
                file_facts=file_facts,
            ),
            resolve_ts_file=_cached_ts_file,
            repo_root=repo_root,
            source_overrides=source_overrides,
        )
    nextjs_start = len(edges)
    edges.extend(nj_res.edges)
    nextjs_edge_range = (nextjs_start, len(edges))

    db_res = resolve_db_contracts(
        file_facts,
        import_map,
        module_index,
        qualified_index,
        reexport_aliases,
        resolve_symbol=lambda expr, f: _resolve_symbol_ref(
            expr,
            import_map.get(f, {}),
            qualified_index,
            reexport_aliases,
            module_index,
            module_path_for_file(f),
            source_file=f,
            file_facts=file_facts,
        ),
    )
    db_start = len(edges)
    edges.extend(db_res.edges)
    db_edge_range = (db_start, len(edges))

    identity = DeclarationIndex(file_facts)
    structured_by_key_raw: dict[str, StructuredTypeInfo] = {}
    key_files: dict[str, str] = {}
    for posix_file, facts in sorted(file_facts.items()):
        for st in facts.structured_types:
            s_key = (
                identity.key_for(posix_file, st.type_symbol)
                or f"{posix_file}::{st.type_symbol}"
            )
            structured_by_key_raw[s_key] = st
            key_files[s_key] = posix_file

    def _resolve_structured_base(symbol_key: str, base_expr: str) -> str | None:
        source_file = key_files.get(symbol_key)
        if source_file is None:
            return None
        resolved = _resolve_symbol_ref(
            base_expr,
            import_map.get(source_file, {}),
            qualified_index,
            reexport_aliases,
            module_index,
            module_path_for_file(source_file),
            source_file=source_file,
            file_facts=file_facts,
        )
        if resolved is None:
            return None
        return identity.key_for(resolved[1], resolved[0]) or resolved[0]

    structured_types_by_key = resolve_structured_inheritance(
        structured_by_key_raw, _resolve_structured_base
    )
    structured_types: dict[str, StructuredTypeInfo] = {
        st.type_symbol: st for st in structured_types_by_key.values()
    }
    for posix_file, facts in sorted(file_facts.items()):
        mod_prefix = module_path_for_file(posix_file)
        file_imports = import_map.get(posix_file, {})
        for usage in facts.structured_usages:
            if usage.usage_kind != "unpack_or_serialize":
                continue
            resolved = _resolve_symbol_ref(
                usage.target_expr,
                file_imports,
                qualified_index,
                reexport_aliases,
                module_index,
                mod_prefix,
                source_file=posix_file,
                file_facts=file_facts,
            )
            if resolved is None:
                continue
            tgt_key = identity.key_for(resolved[1], resolved[0]) or resolved[0]
            if tgt_key not in structured_types_by_key and resolved[0] not in structured_types:
                continue
            src_qn = (
                f"{mod_prefix}.{usage.enclosing_function}"
                if usage.enclosing_function
                else mod_prefix
            )
            edges.append(
                ResolvedEdge(
                    source_file=posix_file,
                    source_name=src_qn,
                    source_line=usage.line,
                    target_file=resolved[1],
                    target_name=resolved[0],
                    target_key=tgt_key if tgt_key in structured_types_by_key else "",
                    edge_type="structured_use",
                    confidence=resolved[2],
                )
            )

    pydantic_models_by_key = {
        (identity.key_for(f, sym) or f"{f}::{sym}"): pm
        for (f, sym), pm in fp_res.pydantic_models_by_file.items()
    }
    component_props_by_key = {
        (identity.key_for(f, sym) or f"{f}::{sym}"): spec
        for (f, sym), spec in nj_res.component_props_by_file.items()
    }

    declaration_keys: dict[tuple[str, str], str] = {}

    def declaration_key(file: str, name: str) -> str:
        pair = (file, name)
        if pair not in declaration_keys:
            declaration_keys[pair] = identity.key_for(file, name) or ""
        return declaration_keys[pair]

    for edge in edges:
        if not edge.source_key:
            edge.source_key = declaration_key(edge.source_file, edge.source_name)
        if not edge.target_key:
            edge.target_key = declaration_key(edge.target_file, edge.target_name)

    return ResolutionResult(
        edges=edges,
        candidate_targets=candidate_targets,
        reexport_aliases=reexport_aliases,
        resolved_routes=fp_res.resolved_routes,
        pydantic_models=fp_res.pydantic_models,
        jsx_prop_slots=nj_res.jsx_prop_slots,
        component_props=nj_res.component_props,
        extra_client_endpoints=nj_res.extra_client_endpoints,
        boundary_violations=nj_res.boundary_violations,
        db_contracts=db_res.records,
        structured_types=structured_types,
        pydantic_models_by_key=pydantic_models_by_key,
        component_props_by_key=component_props_by_key,
        structured_types_by_key=structured_types_by_key,
        warnings=resolution_warnings,
        suppressed_client_sites=nj_res.suppressed_client_sites,
        client_rewrite_evidence=nj_res.client_rewrite_evidence,
        traced_http_calls=nj_res.traced_http_calls,
        has_traced_http_calls=True,
        nextjs_edge_range=nextjs_edge_range,
        core_edge_end=core_edge_end,
        fastapi_edge_range=fastapi_edge_range,
        db_edge_range=db_edge_range,
        unresolved_imports=unresolved_imports,
        reexport_importers=reexport_importers,
    )
