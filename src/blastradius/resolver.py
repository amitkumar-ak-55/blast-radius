"""Import and name resolution — maps calls, type refs, and imports to definitions."""

from __future__ import annotations

import builtins
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from blastradius.indexer import module_path_for_file

_BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins))

if TYPE_CHECKING:
    from blastradius.indexer import CallSite, FileFacts


@dataclass
class ResolvedEdge:
    """A resolved reference between two symbols or modules."""

    source_file: str
    source_name: str  # caller qualified name or module path
    source_line: int
    target_file: str
    target_name: str  # callee qualified name
    edge_type: str  # "call" | "import" | "inheritance" | "type_ref"
    confidence: str  # "direct" | "via-import" | "name-match-only"
    snippet: str = ""


@dataclass
class ResolutionResult:
    """Output of reference resolution across a repository."""

    edges: list[ResolvedEdge]
    reexport_aliases: dict[str, str]  # exported qname -> canonical target qname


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
        strip_src = not has_src_pkg and posix_file.startswith("src/")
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


def _build_import_map(
    file_facts: dict[str, FileFacts],
    module_index: dict[str, str],
    qualified_index: dict[str, list[tuple[str, str]]],
) -> tuple[dict[str, dict[str, tuple[str, str]]], dict[str, str]]:
    """Resolve per-file imports iteratively to handle multi-hop __init__.py and ``*`` re-exports.

    Returns ``(import_map, reexport_aliases)``.
    """
    import_map: dict[str, dict[str, tuple[str, str]]] = {f: {} for f in file_facts}
    reexport_aliases: dict[str, str] = {}
    has_src_pkg = "src/__init__.py" in file_facts

    # Iteratively resolve so chained __init__.py and star re-exports converge cleanly.
    for _ in range(5):
        changed = False
        for posix_file, facts in sorted(file_facts.items()):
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
                    resolved_entry: tuple[str, str] | None = None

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
    del repo_root  # kept for signature clarity; all paths in FileFacts are relative POSIX
    edges: list[ResolvedEdge] = []
    module_index, qualified_index, bare_index = _build_indexes(file_facts)
    import_map, reexport_aliases = _build_import_map(file_facts, module_index, qualified_index)

    # Pre-compute class metadata for inheritance and method lookup.
    class_bases: dict[str, list[str]] = {}
    class_files: dict[str, str] = {}
    for facts in (file_facts[k] for k in sorted(file_facts)):
        for defn in facts.definitions:
            if defn.kind == "class":
                class_bases[defn.qualified_name] = defn.base_classes
                class_files[defn.qualified_name] = defn.file

    for posix_file, facts in sorted(file_facts.items()):
        module_prefix = module_path_for_file(posix_file)
        file_imports = import_map.get(posix_file, {})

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
                init_target = _resolve_method_on_class(
                    resolved[0],
                    "__init__",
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

        # 1. Import edges (from module node to imported symbol/module)
        for imp in facts.imports:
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

        # 2. Inheritance edges & decorator dependency edges
        for defn in facts.definitions:
            if defn.kind == "class":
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

            # 4a. super().method() and self.method()
            if raw.startswith("super()."):
                method_name = raw[8:]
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

            if raw.startswith("self."):
                method_name = raw[5:]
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
            if resolved is not None or raw not in _BUILTIN_NAMES:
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

    return ResolutionResult(edges=edges, reexport_aliases=reexport_aliases)
