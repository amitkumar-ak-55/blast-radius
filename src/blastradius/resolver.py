"""Import and name resolution — maps calls, type refs, and imports to definitions."""

from __future__ import annotations

import builtins
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from blastradius.extractors.db_resolver import DbContractRecord, resolve_db_contracts
from blastradius.extractors.fastapi_resolver import resolve_fastapi_pydantic
from blastradius.extractors.nextjs_resolver import BoundaryViolation, resolve_nextjs_react
from blastradius.extractors.structured_types_inheritance import resolve_structured_inheritance
from blastradius.indexer import TS_EXTENSIONS, module_path_for_file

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


@dataclass
class ResolutionResult:
    """Output of reference resolution across a repository."""

    edges: list[ResolvedEdge]
    reexport_aliases: dict[str, str]  # exported qname -> canonical target qname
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
            module_index.setdefault(mod_path[4:], posix_file)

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


def _norm_posix_rel(base_dir: PurePosixPath, rel_spec: str) -> str | None:
    """Resolve a POSIX relative specifier without escaping repo_root."""
    parts = [p for p in base_dir.parts if p not in ("", ".")]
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
    "dist",
    "build",
    ".next",
    ".blastradius",
})


def _load_ts_path_config(
    repo_root: Path | None,
) -> list[tuple[str, str, dict[str, list[str]]]]:
    """Load (cfg_dir, base_url, paths) from root and subpackage tsconfig/jsconfig files."""
    if repo_root is None:
        return []
    root_resolved = repo_root.resolve()
    found_paths: list[Path] = []
    for cur_dir, dirs, files in os.walk(root_resolved, followlinks=False):
        rel_cur = Path(cur_dir).relative_to(root_resolved)
        if len(rel_cur.parts) >= 3:
            dirs[:] = []
        else:
            dirs[:] = [
                d
                for d in sorted(dirs)
                if d not in _TS_SKIP_DIRS and not d.endswith(".egg-info")
            ]
        for cfg_name in ("tsconfig.json", "jsconfig.json"):
            if cfg_name in files:
                found_paths.append(Path(cur_dir) / cfg_name)

    configs: list[tuple[str, str, dict[str, list[str]]]] = []
    for cfg_path in found_paths:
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


def _probe_ts_candidate(candidate: str, file_facts: dict[str, FileFacts]) -> str | None:
    """Probe exact, extension, .js->.ts ESM alias, and index barrel candidates."""
    norm = candidate.strip("/")
    if not norm:
        return None
    if norm in file_facts:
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
    file_facts: dict[str, FileFacts],
    ts_configs: list[tuple[str, str, dict[str, list[str]]]],
) -> str | None:
    """Resolve a TS/JS import specifier to a repository file path if statically known."""
    spec = specifier.strip().replace("\\", "/")
    if not spec:
        return None

    candidates: list[str] = []
    if spec.startswith("."):
        joined = _norm_posix_rel(PurePosixPath(from_file).parent, spec)
        if joined is not None:
            candidates.append(joined)
    else:
        for cfg_dir, ts_base_url, ts_paths in ts_configs:
            if cfg_dir and not from_file.startswith(f"{cfg_dir}/"):
                continue
            full_base = "/".join(p for p in (cfg_dir, ts_base_url) if p)
            for pat, targets in ts_paths.items():
                if "*" in pat:
                    prefix, suffix = pat.split("*", 1)
                    if spec.startswith(prefix) and spec.endswith(suffix):
                        end_slice = len(spec) - len(suffix) if suffix else None
                        wildcard = spec[len(prefix) : end_slice]
                        for tgt in targets:
                            mapped = tgt.replace("*", wildcard).removeprefix("./")
                            base_p = PurePosixPath(full_base) if full_base else PurePosixPath(".")
                            norm_m = _norm_posix_rel(base_p, mapped)
                            if norm_m is not None:
                                candidates.append(norm_m)
                elif spec == pat:
                    for tgt in targets:
                        cleaned = tgt.removeprefix("./")
                        base_p = PurePosixPath(full_base) if full_base else PurePosixPath(".")
                        norm_m = _norm_posix_rel(base_p, cleaned)
                        if norm_m is not None:
                            candidates.append(norm_m)
            if full_base:
                norm_b = _norm_posix_rel(PurePosixPath(full_base), spec)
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


def _build_import_map(
    file_facts: dict[str, FileFacts],
    module_index: dict[str, str],
    qualified_index: dict[str, list[tuple[str, str]]],
    repo_root: Path | None = None,
) -> tuple[dict[str, dict[str, tuple[str, str]]], dict[str, str]]:
    """Resolve Python and TS/JS imports & re-exports iteratively across files.

    Returns ``(import_map, reexport_aliases)``.
    """
    import_map: dict[str, dict[str, tuple[str, str]]] = {f: {} for f in file_facts}
    reexport_aliases: dict[str, str] = {}
    has_src_pkg = "src/__init__.py" in file_facts
    ts_configs = _load_ts_path_config(repo_root)
    ts_exports = _init_ts_exports(file_facts)

    # Iteratively resolve so chained __init__.py and barrel index.ts re-exports converge cleanly.
    for _ in range(5):
        changed = False
        for posix_file, facts in sorted(file_facts.items()):
            file_map = import_map[posix_file]
            mod_prefix = module_path_for_file(posix_file)

            if facts.language == "typescript":
                exp_map = ts_exports.setdefault(posix_file, {})
                # Resolve `export default Identifier;` when identifier was imported
                if facts.default_export and "default" not in exp_map:
                    if facts.default_export in file_map:
                        exp_map["default"] = file_map[facts.default_export]
                        changed = True

                # Resolve barrel re-exports (`export { x } from ...`, `export * from ...`)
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
                                    changed = True
                                continue
                            for k, v in target_exps.items():
                                if k != "default" and k not in exp_map:
                                    exp_map[k] = v
                                    alias_qn = f"{mod_prefix}.{k}"
                                    if v[0] != alias_qn:
                                        reexport_aliases[alias_qn] = v[0]
                                    changed = True
                            continue
                        exp_name = alias or orig_name
                        if exp_name in exp_map:
                            continue
                        resolved_entry = target_exps.get(orig_name)
                        cand_qn = f"{target_mod}.{orig_name}"
                        if resolved_entry is None and cand_qn in qualified_index:
                            resolved_entry = qualified_index[cand_qn][0]
                        if resolved_entry is not None:
                            exp_map[exp_name] = resolved_entry
                            alias_qn = f"{mod_prefix}.{exp_name}"
                            if resolved_entry[0] != alias_qn:
                                reexport_aliases[alias_qn] = resolved_entry[0]
                            changed = True

                # Resolve ES/CommonJS imports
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
                            continue
                        if imported_name == "*" and alias:
                            file_map[alias] = (target_mod, target_file)
                            changed = True
                            continue
                        resolved_entry = target_exps.get(imported_name)
                        if (
                            resolved_entry is None
                            and imported_name != "default"
                            and f"{target_mod}.{imported_name}" in qualified_index
                        ):
                            resolved_entry = qualified_index[f"{target_mod}.{imported_name}"][0]
                        if resolved_entry is None and imported_name == "default":
                            resolved_entry = (target_mod, target_file)
                        if resolved_entry is not None:
                            file_map[local_name] = resolved_entry
                            changed = True
                continue

            alt_mod_prefix = (
                mod_prefix[4:]
                if (
                    not has_src_pkg
                    and posix_file.startswith("src/")
                    and mod_prefix.startswith("src.")
                )
                else mod_prefix
            )

            for imp in facts.imports:
                if not imp.is_from:
                    for mod_name, alias in imp.names:
                        local_name = alias or mod_name.split(".")[0]
                        target_mod = (
                            mod_name if mod_name in module_index else mod_name.split(".")[0]
                        )
                        if target_mod in module_index and local_name not in file_map:
                            file_map[local_name] = (target_mod, module_index[target_mod])
                            changed = True
                    continue

                resolved_module = _resolve_relative_import(posix_file, imp.module)
                if resolved_module is None:
                    continue

                for imported_name, alias in imp.names:
                    if imported_name == "*":
                        if resolved_module in module_index:
                            target_file = module_index[resolved_module]
                            for exp_name, exp_entry in _module_export_names(
                                target_file, file_facts, import_map
                            ).items():
                                if exp_name not in file_map:
                                    file_map[exp_name] = exp_entry
                                    if posix_file.endswith("__init__.py"):
                                        for mp in {mod_prefix, alt_mod_prefix}:
                                            alias_qn = f"{mp}.{exp_name}"
                                            if exp_entry[0] != alias_qn:
                                                reexport_aliases[alias_qn] = exp_entry[0]
                                    changed = True
                        continue

                    local_name = alias or imported_name
                    if local_name in file_map:
                        continue

                    candidate_qn = f"{resolved_module}.{imported_name}"
                    resolved_entry = None

                    if candidate_qn in qualified_index:
                        resolved_entry = qualified_index[candidate_qn][0]
                    elif resolved_module in module_index:
                        target_file = module_index[resolved_module]
                        target_map = import_map.get(target_file, {})
                        if imported_name in target_map:
                            resolved_entry = target_map[imported_name]
                    if resolved_entry is None and candidate_qn in module_index:
                        resolved_entry = (candidate_qn, module_index[candidate_qn])

                    if resolved_entry is not None:
                        file_map[local_name] = resolved_entry
                        if posix_file.endswith("__init__.py"):
                            for mp in {mod_prefix, alt_mod_prefix}:
                                alias_qn = f"{mp}.{local_name}"
                                if resolved_entry[0] != alias_qn:
                                    reexport_aliases[alias_qn] = resolved_entry[0]
                        changed = True

        if not changed:
            break

    return import_map, reexport_aliases


def _resolve_symbol_ref(
    name: str,
    file_imports: dict[str, tuple[str, str]],
    qualified_index: dict[str, list[tuple[str, str]]],
    reexport_aliases: dict[str, str],
    module_index: dict[str, str],
    module_prefix: str,
) -> tuple[str, str, str] | None:
    """Resolve a simple or dotted name via file imports, qualified names, or module defs."""
    if "." not in name:
        if name in file_imports:
            qn, f = file_imports[name]
            return (qn, f, "direct")
        local_qn = f"{module_prefix}.{name}"
        if local_qn in qualified_index:
            qn, f = qualified_index[local_qn][0]
            return (qn, f, "direct")
        if name in qualified_index:
            qn, f = qualified_index[name][0]
            return (qn, f, "direct")
        return None

    parts = name.split(".")
    head, tail = parts[0], ".".join(parts[1:])
    if head in file_imports:
        head_qn, _ = file_imports[head]
        candidate = f"{head_qn}.{tail}"
        canonical = reexport_aliases.get(candidate, candidate)
        if canonical in qualified_index:
            qn, f = qualified_index[canonical][0]
            return (qn, f, "direct")
        if candidate in module_index:
            return (candidate, module_index[candidate], "direct")

    canonical_full = reexport_aliases.get(name, name)
    if canonical_full in qualified_index:
        qn, f = qualified_index[canonical_full][0]
        return (qn, f, "direct")

    local_full = f"{module_prefix}.{name}"
    if local_full in qualified_index:
        qn, f = qualified_index[local_full][0]
        return (qn, f, "direct")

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
) -> tuple[str, str, str] | None:
    """Resolve ``super().method()`` on statically known base classes of class_qn."""
    c_file = class_files.get(class_qn, "")
    c_mod = module_path_for_file(c_file) if c_file else ""
    c_imports = class_imports.get(c_file, {})
    for base in class_bases.get(class_qn, []):
        resolved_base = _resolve_symbol_ref(
            base, c_imports, qualified_index, reexport_aliases, module_index, c_mod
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
) -> tuple[str, str, str] | None:
    """Resolve method_name on class_qn or its statically resolved base classes."""
    if visited is None:
        visited = set()
    if class_qn in visited:
        return None
    visited.add(class_qn)

    direct_qn = f"{class_qn}.{method_name}"
    if direct_qn in qualified_index:
        qn, f = qualified_index[direct_qn][0]
        return (qn, f, "direct")

    bases = class_bases.get(class_qn, [])
    c_file = class_files.get(class_qn, "")
    c_mod = module_path_for_file(c_file) if c_file else ""
    c_imports = class_imports.get(c_file, {})

    for base in bases:
        resolved_base = _resolve_symbol_ref(
            base, c_imports, qualified_index, reexport_aliases, module_index, c_mod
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


def resolve_references(
    file_facts: dict[str, FileFacts],
    repo_root: Path | None = None,
) -> ResolutionResult:
    """Resolve imports, calls, type annotations, and inheritance across a repo."""
    edges: list[ResolvedEdge] = []
    module_index, qualified_index, bare_index = _build_indexes(file_facts)
    import_map, reexport_aliases = _build_import_map(
        file_facts, module_index, qualified_index, repo_root=repo_root
    )
    ts_configs = _load_ts_path_config(repo_root)

    # Pre-compute class metadata for inheritance and method lookup.
    class_bases: dict[str, list[str]] = {}
    class_files: dict[str, str] = {}
    for facts in (file_facts[k] for k in sorted(file_facts)):
        for defn in facts.definitions:
            if defn.kind in ("class", "interface"):
                class_bases[defn.qualified_name] = defn.base_classes
                class_files[defn.qualified_name] = defn.file

    for posix_file, facts in sorted(file_facts.items()):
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
                for match_qn, match_file in bare_index.get(fallback_name, []):
                    edges.append(
                        ResolvedEdge(
                            source_file=_posix_file,
                            source_name=src_qn,
                            source_line=call_obj.line,
                            target_file=match_file,
                            target_name=match_qn,
                            edge_type="call",
                            confidence="name-match-only",
                            snippet=call_obj.snippet,
                        )
                    )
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
                    )
                    if class_qn
                    else None
                )
                emit_call(resolved, method_name, call)
                continue

            # 4b. Dotted call: obj.method() or mod.func()
            if "." in raw:
                resolved = _resolve_symbol_ref(
                    raw,
                    file_imports,
                    qualified_index,
                    reexport_aliases,
                    module_index,
                    module_prefix,
                )
                if resolved is None and call.receiver_type:
                    recv = _resolve_symbol_ref(
                        call.receiver_type,
                        file_imports,
                        qualified_index,
                        reexport_aliases,
                        module_index,
                        module_prefix,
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
                            )
                emit_call(resolved, raw.rsplit(".", 1)[-1], call)
                continue

            # 4c. Simple bare call
            resolved = _resolve_symbol_ref(
                raw,
                file_imports,
                qualified_index,
                reexport_aliases,
                module_index,
                module_prefix,
            )
            if resolved is not None or raw not in builtin_set:
                emit_call(resolved, raw, call)

        # 5. Dotted string literal refs (e.g. mock.patch("pkg.mod.func")) -> name-match-only
        for str_val, str_line, enclosing in facts.string_refs:
            canonical = reexport_aliases.get(str_val, str_val)
            matched_targets = qualified_index.get(canonical, [])
            if not matched_targets:
                suffix = f".{str_val}"
                matched_targets = [
                    entry
                    for qn, entries in qualified_index.items()
                    if qn.endswith(suffix)
                    for entry in entries
                ]
            source_qn = f"{module_prefix}.{enclosing}" if enclosing else module_prefix
            for tgt_qn, tgt_file in matched_targets:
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
        ),
        resolve_rel_mod=_resolve_relative_import,
    )
    edges.extend(fp_res.edges)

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
        ),
        resolve_ts_file=lambda f, spec: _resolve_ts_module_file(
            f, spec, file_facts, ts_configs
        ),
    )
    edges.extend(nj_res.edges)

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
        ),
    )
    edges.extend(db_res.edges)

    structured_types: dict[str, StructuredTypeInfo] = {}
    type_files: dict[str, str] = {}
    for posix_file, facts in sorted(file_facts.items()):
        for st in facts.structured_types:
            structured_types[st.type_symbol] = st
            type_files[st.type_symbol] = posix_file

    def _resolve_structured_base(symbol: str, base_expr: str) -> str | None:
        source_file = type_files.get(symbol)
        if source_file is None:
            return None
        resolved = _resolve_symbol_ref(
            base_expr,
            import_map.get(source_file, {}),
            qualified_index,
            reexport_aliases,
            module_index,
            module_path_for_file(source_file),
        )
        return resolved[0] if resolved is not None else None

    structured_types = resolve_structured_inheritance(
        structured_types, _resolve_structured_base
    )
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
            )
            if resolved is None or resolved[0] not in structured_types:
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
                    edge_type="structured_use",
                    confidence=resolved[2],
                )
            )

    return ResolutionResult(
        edges=edges,
        reexport_aliases=reexport_aliases,
        resolved_routes=fp_res.resolved_routes,
        pydantic_models=fp_res.pydantic_models,
        jsx_prop_slots=nj_res.jsx_prop_slots,
        component_props=nj_res.component_props,
        extra_client_endpoints=nj_res.extra_client_endpoints,
        boundary_violations=nj_res.boundary_violations,
        db_contracts=db_res.records,
        structured_types=structured_types,
    )
