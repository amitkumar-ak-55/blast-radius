"""Tree-sitter based parser for TypeScript, TSX, JavaScript, and JSX files."""

from __future__ import annotations

import sys
from pathlib import Path

import tree_sitter
import tree_sitter_typescript

from blastradius.indexer import (
    Assignment,
    CallSite,
    ContractEndpoint,
    Definition,
    EnvKeyRef,
    FileFacts,
    ImportInfo,
    StateAccess,
    TypeRef,
    module_path_for_file,
    parse_file,
    snippet_at,
)

_TS_LANGUAGE = tree_sitter.Language(tree_sitter_typescript.language_typescript())
_TSX_LANGUAGE = tree_sitter.Language(tree_sitter_typescript.language_tsx())
_TS_PARSER = tree_sitter.Parser(_TS_LANGUAGE)
_TSX_PARSER = tree_sitter.Parser(_TSX_LANGUAGE)

_TS_BUILTIN_TYPES: frozenset[str] = frozenset({
    "any",
    "bigint",
    "boolean",
    "never",
    "null",
    "number",
    "object",
    "string",
    "symbol",
    "undefined",
    "unknown",
    "void",
    "Array",
    "Promise",
    "Record",
    "Partial",
    "Required",
    "Readonly",
    "Pick",
    "Omit",
    "Exclude",
    "Extract",
    "NonNullable",
    "ReturnType",
    "Parameters",
    "Set",
    "Map",
    "JSX",
    "React",
})


def _node_text(node: tree_sitter.Node, src_bytes: bytes) -> str:
    """Decode UTF-8 slice corresponding to a tree-sitter node."""
    return src_bytes[node.start_byte : node.end_byte].decode("utf-8")


def _line_of(node: tree_sitter.Node) -> int:
    """Return 1-based start line number of a tree-sitter node."""
    return node.start_point.row + 1


def _end_line_of(node: tree_sitter.Node) -> int:
    """Return 1-based end line number of a tree-sitter node."""
    return max(node.start_point.row + 1, node.end_point.row + 1)


def _strip_quotes(text: str) -> str:
    """Strip surrounding JS/TS quotes from a string literal."""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"', "`"):
        return text[1:-1]
    return text


def _extract_callee_name(node: tree_sitter.Node, src_bytes: bytes) -> str | None:
    """Convert identifier, super.attr, or member_expression into a dotted name."""
    ntype = node.type
    if ntype in (
        "identifier",
        "type_identifier",
        "property_identifier",
        "meta_property",
        "this",
        "super",
    ):
        return _node_text(node, src_bytes)
    if ntype in ("member_expression", "nested_identifier", "nested_type_identifier"):
        obj = node.child_by_field_name("object") or (
            node.children[0] if node.children else None
        )
        prop = node.child_by_field_name("property") or (
            node.children[-1] if node.children else None
        )
        if obj is not None and prop is not None:
            left = _extract_callee_name(obj, src_bytes)
            right = _node_text(prop, src_bytes)
            if left and right:
                return f"{left}.{right}"
    if ntype == "parenthesized_expression" and node.named_children:
        return _extract_callee_name(node.named_children[0], src_bytes)
    return None


def _extract_type_identifiers(node: tree_sitter.Node, src_bytes: bytes) -> list[str]:
    """Collect referenced non-builtin type identifiers within a type subtree."""
    found: list[str] = []
    seen: set[str] = set()
    stack = [node]
    while stack:
        cur = stack.pop()
        if cur.type in ("type_identifier", "identifier"):
            name = _node_text(cur, src_bytes)
            if name and name not in _TS_BUILTIN_TYPES and name not in seen:
                seen.add(name)
                found.append(name)
        elif cur.type == "nested_type_identifier":
            dotted = _extract_callee_name(cur, src_bytes)
            if dotted and dotted not in seen:
                seen.add(dotted)
                found.append(dotted)
            continue
        stack.extend(reversed(cur.children))
    return found


def _first_jsdoc_line(node: tree_sitter.Node, src_bytes: bytes) -> str:
    """Extract first non-empty comment line directly preceding node."""
    prev = node.prev_sibling
    if prev is None or prev.type != "comment":
        return ""
    # Only treat adjacent comment immediately above the node as its docstring.
    if node.start_point.row - prev.end_point.row > 1:
        return ""
    raw = _node_text(prev, src_bytes).strip()
    for line in raw.splitlines():
        cleaned = line.strip()
        for prefix in ("/**", "/*", "//", "*/", "*"):
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix) :].strip()
        cleaned = cleaned.removesuffix("*/").strip()
        if cleaned:
            return cleaned
    return ""


def _parse_params(
    params_node: tree_sitter.Node | None,
    src_bytes: bytes,
) -> tuple[list[str], dict[str, str], dict[str, str]]:
    """Extract parameter display list, annotations, and local type map."""
    param_parts: list[str] = []
    param_annots: dict[str, str] = {}
    local_types: dict[str, str] = {}
    if params_node is None:
        return param_parts, param_annots, local_types

    for child in params_node.named_children:
        if child.type not in (
            "required_parameter",
            "optional_parameter",
            "rest_parameter",
        ):
            continue
        text = " ".join(_node_text(child, src_bytes).split())
        param_parts.append(text)
        pat = child.child_by_field_name("pattern")
        if pat is None:
            for sub in child.named_children:
                if sub.type in ("identifier", "rest_pattern"):
                    pat = sub
                    break
        name = _node_text(pat, src_bytes).lstrip(".") if pat is not None else ""
        type_node = child.child_by_field_name("type")
        if type_node is None:
            for sub in child.named_children:
                if sub.type == "type_annotation":
                    type_node = sub
                    break
        if name and type_node is not None:
            ann = _node_text(type_node, src_bytes).lstrip(":").strip()
            param_annots[name] = ann
            type_ids = _extract_type_identifiers(type_node, src_bytes)
            if len(type_ids) == 1:
                local_types[name] = type_ids[0]
    return param_parts, param_annots, local_types


def _return_type_str(
    node: tree_sitter.Node, src_bytes: bytes
) -> tuple[str, tree_sitter.Node | None]:
    """Return cleaned return annotation string and its AST node if present."""
    ret = node.child_by_field_name("return_type")
    if ret is None:
        for ch in node.named_children:
            if ch.type == "type_annotation":
                ret = ch
                break
    if ret is None:
        return "", None
    return _node_text(ret, src_bytes).lstrip(":").strip(), ret


def _decorator_names(
    decorators: list[tree_sitter.Node], src_bytes: bytes
) -> list[str]:
    """Extract readable decorator names from decorator nodes."""
    names: list[str] = []
    for dec in decorators:
        inner: tree_sitter.Node | None = dec.named_children[0] if dec.named_children else None
        if inner is not None and inner.type == "call_expression":
            fn = inner.child_by_field_name("function")
            name = _extract_callee_name(fn, src_bytes) if fn is not None else None
        elif inner is not None:
            name = _extract_callee_name(inner, src_bytes)
        else:
            name = None
        names.append(name or "<complex>")
    return names


_TS_MUTATING_METHODS: frozenset[str] = frozenset({
    "add",
    "clear",
    "delete",
    "pop",
    "push",
    "set",
    "splice",
    "unshift",
})
_TS_HTTP_VERBS: frozenset[str] = frozenset({"get", "post", "put", "patch", "delete"})
_TS_SERVER_RECEIVERS: frozenset[str] = frozenset({"app", "router", "fastify", "server"})
_TS_CLIENT_RECEIVERS: frozenset[str] = frozenset({"axios", "api", "http", "client"})


def _collect_ts_module_globals(root: tree_sitter.Node, src_bytes: bytes) -> set[str]:
    """Collect non-function top-level variable names in a TS/JS module."""
    names: set[str] = set()
    for stmt in root.named_children:
        target = stmt
        if stmt.type == "export_statement":
            decl = stmt.child_by_field_name("declaration")
            if decl is None:
                continue
            target = decl
        if target.type not in ("lexical_declaration", "variable_declaration"):
            continue
        for ch in target.named_children:
            if ch.type != "variable_declarator":
                continue
            name_node = ch.child_by_field_name("name")
            val_node = ch.child_by_field_name("value")
            if name_node is None or name_node.type != "identifier":
                continue
            if val_node is not None and val_node.type in ("arrow_function", "function_expression"):
                continue
            names.add(_node_text(name_node, src_bytes))
    return names


class _TsFactExtractor:
    """Tree-sitter walker producing normalized FileFacts for TS/TSX/JS/JSX."""

    def __init__(
        self,
        file_posix: str,
        source: str,
        lines: list[str],
        module_globals: set[str] | None = None,
    ) -> None:
        self.file = file_posix
        self.src_bytes = source.encode("utf-8")
        self._lines = lines
        self.facts = FileFacts(file=file_posix, line_count=len(lines), language="typescript")
        self._scope_stack: list[str] = []
        self._local_types_stack: list[dict[str, str]] = [{}]
        self._module_globals: set[str] = set(module_globals or ())

    @property
    def _current_scope(self) -> str:
        return ".".join(self._scope_stack)

    @property
    def _current_locals(self) -> dict[str, str]:
        return self._local_types_stack[-1]

    def _qualify(self, name: str) -> str:
        mod_prefix = module_path_for_file(self.file)
        if self._scope_stack:
            return f"{mod_prefix}.{'.'.join(self._scope_stack)}.{name}"
        return f"{mod_prefix}.{name}"

    def _record_type_refs(self, node: tree_sitter.Node | None, line: int) -> None:
        if node is None:
            return
        snip = snippet_at(self._lines, line)
        for name in _extract_type_identifiers(node, self.src_bytes):
            self.facts.type_refs.append(
                TypeRef(
                    raw_name=name,
                    file=self.file,
                    line=line,
                    enclosing_function=self._current_scope,
                    snippet=snip,
                )
            )

    def _record_decorators(self, decorators: list[tree_sitter.Node]) -> None:
        for dec in decorators:
            inner = dec.named_children[0] if dec.named_children else None
            if inner is None:
                continue
            target = (
                inner.child_by_field_name("function")
                if inner.type == "call_expression"
                else inner
            )
            if target is None:
                continue
            name = _extract_callee_name(target, self.src_bytes)
            if name:
                ln = _line_of(dec)
                self.facts.calls.append(
                    CallSite(
                        raw_name=name,
                        file=self.file,
                        line=ln,
                        enclosing_function=self._current_scope,
                        snippet=snippet_at(self._lines, ln),
                    )
                )

    def _record_import(self, node: tree_sitter.Node) -> None:
        source_node = node.child_by_field_name("source")
        if source_node is None:
            return
        mod = _strip_quotes(_node_text(source_node, self.src_bytes))
        line = _line_of(node)
        names: list[tuple[str, str | None]] = []
        clause = next((c for c in node.named_children if c.type == "import_clause"), None)
        if clause is not None:
            for ch in clause.named_children:
                if ch.type == "identifier":
                    names.append(("default", _node_text(ch, self.src_bytes)))
                elif ch.type == "namespace_import":
                    ident = next((s for s in ch.named_children if s.type == "identifier"), None)
                    if ident is not None:
                        names.append(("*", _node_text(ident, self.src_bytes)))
                elif ch.type == "named_imports":
                    for spec in ch.named_children:
                        if spec.type != "import_specifier":
                            continue
                        orig = spec.child_by_field_name("name")
                        alias = spec.child_by_field_name("alias")
                        if orig is not None:
                            names.append((
                                _node_text(orig, self.src_bytes),
                                _node_text(alias, self.src_bytes) if alias is not None else None,
                            ))
        self.facts.imports.append(
            ImportInfo(module=mod, names=names, file=self.file, line=line, is_from=True)
        )

    def _record_export(self, node: tree_sitter.Node) -> None:
        decorators = [c for c in node.children if c.type == "decorator"]
        is_default = any(c.type == "default" for c in node.children)
        source_node = node.child_by_field_name("source")
        line = _line_of(node)

        # Barrel re-exports: `export { a, b as c } from "./inner"` or `export * from "./all"`
        if source_node is not None:
            mod = _strip_quotes(_node_text(source_node, self.src_bytes))
            reexport_names: list[tuple[str, str | None]] = []
            has_star = any(c.type == "*" for c in node.children)
            if has_star:
                ns = next((c for c in node.named_children if c.type == "namespace_export"), None)
                if ns is not None and ns.named_children:
                    reexport_names.append(("*", _node_text(ns.named_children[0], self.src_bytes)))
                else:
                    reexport_names.append(("*", None))
            clause = next((c for c in node.named_children if c.type == "export_clause"), None)
            if clause is not None:
                for spec in clause.named_children:
                    if spec.type != "export_specifier":
                        continue
                    orig = spec.child_by_field_name("name")
                    alias = spec.child_by_field_name("alias")
                    if orig is not None:
                        orig_name = _node_text(orig, self.src_bytes)
                        alias_name = (
                            _node_text(alias, self.src_bytes) if alias is not None else None
                        )
                        reexport_names.append((orig_name, alias_name))
                        self.facts.exported_names.append(alias_name or orig_name)
            self.facts.reexports.append(
                ImportInfo(
                    module=mod,
                    names=reexport_names,
                    file=self.file,
                    line=line,
                    is_from=True,
                )
            )
            return

        # `export default Foo;` or `export { Foo, Bar as Baz };`
        clause = next((c for c in node.named_children if c.type == "export_clause"), None)
        if clause is not None:
            for spec in clause.named_children:
                if spec.type == "export_specifier":
                    orig = spec.child_by_field_name("name")
                    alias = spec.child_by_field_name("alias")
                    if orig is not None:
                        self.facts.exported_names.append(
                            _node_text(alias or orig, self.src_bytes)
                        )
            return

        decl = node.child_by_field_name("declaration")
        if decl is None:
            for ch in node.named_children:
                if ch.type not in ("decorator",):
                    decl = ch
                    break
        if decl is None:
            return

        if is_default and decl.type == "identifier":
            self.facts.default_export = _node_text(decl, self.src_bytes)
            return

        self._visit_declaration(
            decl,
            export_node=node,
            decorators=decorators,
            is_exported=True,
            is_default=is_default,
        )

    def _visit_declaration(
        self,
        node: tree_sitter.Node,
        *,
        export_node: tree_sitter.Node | None = None,
        decorators: list[tree_sitter.Node] | None = None,
        is_exported: bool = False,
        is_default: bool = False,
    ) -> None:
        ntype = node.type
        doc_node = export_node if export_node is not None else node
        start_line = _line_of(export_node if export_node is not None else node)
        end_line = _end_line_of(export_node if export_node is not None else node)
        decs = decorators or []

        if ntype in ("function_declaration", "generator_function_declaration"):
            self._handle_function(
                node,
                name_node=node.child_by_field_name("name"),
                start_line=start_line,
                end_line=end_line,
                doc_node=doc_node,
                decorators=decs,
                is_exported=is_exported,
                is_default=is_default,
            )
            return

        if ntype in ("class_declaration", "abstract_class_declaration"):
            self._handle_class(
                node,
                start_line=start_line,
                end_line=end_line,
                doc_node=doc_node,
                decorators=decs,
                is_exported=is_exported,
                is_default=is_default,
            )
            return

        if ntype == "interface_declaration":
            self._handle_interface(
                node,
                start_line=start_line,
                end_line=end_line,
                doc_node=doc_node,
                is_exported=is_exported,
            )
            return

        if ntype == "type_alias_declaration":
            self._handle_type_alias(
                node,
                start_line=start_line,
                end_line=end_line,
                doc_node=doc_node,
                is_exported=is_exported,
            )
            return

        if ntype in ("lexical_declaration", "variable_declaration"):
            self._handle_var_declaration(
                node,
                start_line=start_line,
                end_line=end_line,
                doc_node=doc_node,
                is_exported=is_exported,
                is_default=is_default,
            )
            return

        if ntype in ("arrow_function", "function_expression") and is_default:
            self._handle_function(
                node,
                name_node=node.child_by_field_name("name"),
                fallback_name="default",
                start_line=start_line,
                end_line=end_line,
                doc_node=doc_node,
                decorators=decs,
                is_exported=True,
                is_default=True,
            )
            return

        self._visit_children(node)

    def _handle_function(
        self,
        node: tree_sitter.Node,
        *,
        name_node: tree_sitter.Node | None,
        fallback_name: str = "",
        start_line: int,
        end_line: int,
        doc_node: tree_sitter.Node,
        decorators: list[tree_sitter.Node],
        is_exported: bool,
        is_default: bool,
        forced_kind: str | None = None,
    ) -> None:
        name = _node_text(name_node, self.src_bytes) if name_node is not None else fallback_name
        if not name:
            self._visit_children(node)
            return

        self._record_decorators(decorators)
        qname = self._qualify(name)
        params_node = node.child_by_field_name("parameters")
        param_parts, param_annots, local_types = _parse_params(params_node, self.src_bytes)
        ret_str, ret_node = _return_type_str(node, self.src_bytes)
        is_async = any(ch.type == "async" for ch in node.children)

        if forced_kind:
            kind = forced_kind
        else:
            kind = "function"

        prefix = "async " if is_async else ""
        if kind == "method":
            sig = f"{prefix}{name}({', '.join(param_parts)})"
        else:
            exp_prefix = "export " if is_exported and not self._scope_stack else ""
            sig = f"{exp_prefix}{prefix}function {name}({', '.join(param_parts)})"
        if ret_str:
            sig = f"{sig}: {ret_str}"

        self.facts.definitions.append(
            Definition(
                name=name,
                qualified_name=qname,
                file=self.file,
                line_start=start_line,
                line_end=end_line,
                kind=kind,
                signature=sig,
                docstring=_first_jsdoc_line(doc_node, self.src_bytes),
                decorators=_decorator_names(decorators, self.src_bytes),
                parameter_annotations=param_annots,
                return_annotation=ret_str,
            )
        )
        if not self._scope_stack and is_exported:
            self.facts.exported_names.append(name)
            if is_default:
                self.facts.default_export = name

        self._record_type_refs(params_node, _line_of(node))
        self._record_type_refs(ret_node, _line_of(node))

        self._scope_stack.append(name)
        self._local_types_stack.append(dict(local_types))
        body = node.child_by_field_name("body")
        if body is not None:
            self._visit_node(body)
        self._local_types_stack.pop()
        self._scope_stack.pop()

    def _handle_class(
        self,
        node: tree_sitter.Node,
        *,
        start_line: int,
        end_line: int,
        doc_node: tree_sitter.Node,
        decorators: list[tree_sitter.Node],
        is_exported: bool,
        is_default: bool,
    ) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = _node_text(name_node, self.src_bytes)
        all_decs = decorators + [c for c in node.children if c.type == "decorator"]
        self._record_decorators(all_decs)

        bases: list[str] = []
        heritage = next((c for c in node.named_children if c.type == "class_heritage"), None)
        if heritage is not None:
            for clause in heritage.named_children:
                for sub in clause.named_children:
                    bname = _extract_callee_name(sub, self.src_bytes)
                    if bname:
                        bases.append(bname)
                    else:
                        bases.extend(_extract_type_identifiers(sub, self.src_bytes))
            self._record_type_refs(heritage, _line_of(node))

        exp_prefix = "export " if is_exported and not self._scope_stack else ""
        sig = f"{exp_prefix}class {name}"
        if heritage is not None:
            sig = f"{sig} {' '.join(_node_text(heritage, self.src_bytes).split())}"

        qname = self._qualify(name)
        self.facts.definitions.append(
            Definition(
                name=name,
                qualified_name=qname,
                file=self.file,
                line_start=start_line,
                line_end=end_line,
                kind="class",
                signature=sig,
                docstring=_first_jsdoc_line(doc_node, self.src_bytes),
                decorators=_decorator_names(all_decs, self.src_bytes),
                base_classes=bases,
            )
        )
        if not self._scope_stack and is_exported:
            self.facts.exported_names.append(name)
            if is_default:
                self.facts.default_export = name

        self._scope_stack.append(name)
        self._local_types_stack.append({})
        body = node.child_by_field_name("body")
        if body is not None:
            self._visit_class_body(body)
        self._local_types_stack.pop()
        self._scope_stack.pop()

    def _visit_class_body(self, body: tree_sitter.Node) -> None:
        pending_decs: list[tree_sitter.Node] = []
        for ch in body.named_children:
            if ch.type == "decorator":
                pending_decs.append(ch)
                continue
            if ch.type == "method_definition":
                decs = pending_decs + [c for c in ch.children if c.type == "decorator"]
                pending_decs = []
                start = _line_of(decs[0]) if decs else _line_of(ch)
                self._handle_function(
                    ch,
                    name_node=ch.child_by_field_name("name"),
                    start_line=start,
                    end_line=_end_line_of(ch),
                    doc_node=ch,
                    decorators=decs,
                    is_exported=False,
                    is_default=False,
                    forced_kind="method",
                )
            else:
                pending_decs = []
                self._visit_node(ch)

    def _handle_interface(
        self,
        node: tree_sitter.Node,
        *,
        start_line: int,
        end_line: int,
        doc_node: tree_sitter.Node,
        is_exported: bool,
    ) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = _node_text(name_node, self.src_bytes)
        ext = next((c for c in node.named_children if c.type == "extends_type_clause"), None)
        bases = _extract_type_identifiers(ext, self.src_bytes) if ext is not None else []
        exp_prefix = "export " if is_exported and not self._scope_stack else ""
        sig = f"{exp_prefix}interface {name}"
        if ext is not None:
            sig = f"{sig} {' '.join(_node_text(ext, self.src_bytes).split())}"

        self.facts.definitions.append(
            Definition(
                name=name,
                qualified_name=self._qualify(name),
                file=self.file,
                line_start=start_line,
                line_end=end_line,
                kind="interface",
                signature=sig,
                docstring=_first_jsdoc_line(doc_node, self.src_bytes),
                base_classes=bases,
            )
        )
        if not self._scope_stack and is_exported:
            self.facts.exported_names.append(name)
        body = node.child_by_field_name("body")
        self._record_type_refs(ext, _line_of(node))
        if body is not None:
            self._record_type_refs(body, _line_of(node))

    def _handle_type_alias(
        self,
        node: tree_sitter.Node,
        *,
        start_line: int,
        end_line: int,
        doc_node: tree_sitter.Node,
        is_exported: bool,
    ) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = _node_text(name_node, self.src_bytes)
        val_node = node.child_by_field_name("value")
        exp_prefix = "export " if is_exported and not self._scope_stack else ""
        rhs = " ".join(_node_text(val_node, self.src_bytes).split()) if val_node else ""
        sig = f"{exp_prefix}type {name} = {rhs}" if rhs else f"{exp_prefix}type {name}"

        self.facts.definitions.append(
            Definition(
                name=name,
                qualified_name=self._qualify(name),
                file=self.file,
                line_start=start_line,
                line_end=end_line,
                kind="type",
                signature=sig,
                docstring=_first_jsdoc_line(doc_node, self.src_bytes),
            )
        )
        if not self._scope_stack and is_exported:
            self.facts.exported_names.append(name)
        self._record_type_refs(val_node, _line_of(node))

    def _handle_var_declaration(
        self,
        node: tree_sitter.Node,
        *,
        start_line: int,
        end_line: int,
        doc_node: tree_sitter.Node,
        is_exported: bool,
        is_default: bool,
    ) -> None:
        for ch in node.named_children:
            if ch.type != "variable_declarator":
                continue
            name_node = ch.child_by_field_name("name")
            value_node = ch.child_by_field_name("value")
            type_node = ch.child_by_field_name("type")
            var_name = _node_text(name_node, self.src_bytes) if name_node is not None else ""

            if type_node is not None:
                self._record_type_refs(type_node, _line_of(ch))
                if var_name:
                    tids = _extract_type_identifiers(type_node, self.src_bytes)
                    if len(tids) == 1:
                        self._current_locals[var_name] = tids[0]

            if value_node is None:
                continue

            if value_node.type in ("arrow_function", "function_expression") and var_name:
                self._handle_function(
                    value_node,
                    name_node=name_node,
                    start_line=start_line,
                    end_line=end_line,
                    doc_node=doc_node,
                    decorators=[],
                    is_exported=is_exported,
                    is_default=is_default,
                )
                continue

            # CommonJS `const x = require("./mod")` or `const { a } = require("./mod")`
            if self._try_record_require(name_node, value_node, _line_of(ch)):
                self._visit_node(value_node)
                continue

            if value_node.type == "new_expression" and var_name:
                ctor = value_node.child_by_field_name("constructor")
                ctor_name = (
                    _extract_callee_name(ctor, self.src_bytes) if ctor is not None else None
                )
                if ctor_name:
                    self._current_locals[var_name] = ctor_name

            if not self._scope_stack and var_name:
                if is_exported:
                    self.facts.exported_names.append(var_name)
                if value_node.type in ("identifier", "member_expression"):
                    rhs_name = _extract_callee_name(value_node, self.src_bytes)
                else:
                    rhs_name = _node_text(value_node, self.src_bytes)[:120]
                if rhs_name:
                    self.facts.assignments.append(
                        Assignment(
                            name=var_name,
                            file=self.file,
                            line=_line_of(ch),
                            value_source=rhs_name,
                        )
                    )

            self._visit_node(value_node)

    def _try_record_require(
        self,
        name_node: tree_sitter.Node | None,
        value_node: tree_sitter.Node,
        line: int,
    ) -> bool:
        if value_node.type != "call_expression":
            return False
        fn = value_node.child_by_field_name("function")
        if fn is None or _node_text(fn, self.src_bytes) != "require":
            return False
        args = value_node.child_by_field_name("arguments")
        if args is None or not args.named_children:
            return False
        first_arg = args.named_children[0]
        if first_arg.type != "string":
            return False
        mod = _strip_quotes(_node_text(first_arg, self.src_bytes))
        names: list[tuple[str, str | None]] = []
        if name_node is not None and name_node.type == "identifier":
            names.append(("*", _node_text(name_node, self.src_bytes)))
        elif name_node is not None and name_node.type == "object_pattern":
            for prop in name_node.named_children:
                if prop.type == "shorthand_property_identifier_pattern":
                    names.append((_node_text(prop, self.src_bytes), None))
                elif prop.type == "pair_pattern":
                    key = prop.child_by_field_name("key")
                    val = prop.child_by_field_name("value")
                    if key is not None and val is not None:
                        names.append((
                            _node_text(key, self.src_bytes),
                            _node_text(val, self.src_bytes),
                        ))
        self.facts.imports.append(
            ImportInfo(module=mod, names=names, file=self.file, line=line, is_from=True)
        )
        return True

    def _record_ts_env_node(
        self,
        node: tree_sitter.Node,
        *,
        access_kind: str = "read",
    ) -> bool:
        """Record process.env.KEY / import.meta.env.KEY reads/writes if node matches."""
        key: str | None = None
        if node.type == "member_expression":
            dotted = _extract_callee_name(node, self.src_bytes)
            if dotted:
                for prefix in ("process.env.", "import.meta.env."):
                    if dotted.startswith(prefix):
                        tail = dotted[len(prefix) :]
                        if tail and "." not in tail:
                            key = tail
                        break
        elif node.type == "subscript_expression":
            obj = node.child_by_field_name("object")
            idx = node.child_by_field_name("index")
            if obj is not None and idx is not None and idx.type == "string":
                obj_name = _extract_callee_name(obj, self.src_bytes)
                if obj_name in ("process.env", "import.meta.env"):
                    key = _strip_quotes(_node_text(idx, self.src_bytes)).strip()
        if not key:
            return False
        ln = _line_of(node)
        self.facts.env_refs.append(
            EnvKeyRef(
                key=key,
                file=self.file,
                line=ln,
                enclosing_function=self._current_scope,
                access_kind=access_kind,
                snippet=snippet_at(self._lines, ln),
            )
        )
        return True

    def _record_ts_endpoint_call(
        self,
        raw: str,
        call_node: tree_sitter.Node,
        ln: int,
    ) -> None:
        """Record fetch() and router/axios HTTP endpoint references."""
        args = call_node.child_by_field_name("arguments")
        if args is None or not args.named_children:
            return
        first_arg = args.named_children[0]
        if first_arg.type not in ("string", "template_string"):
            return
        raw_arg = _strip_quotes(_node_text(first_arg, self.src_bytes)).strip()
        if not raw_arg.startswith("/"):
            return
        clean_path = raw_arg.split("?", 1)[0]
        mod_prefix = module_path_for_file(self.file)
        sym_qn = f"{mod_prefix}.{self._current_scope}" if self._current_scope else mod_prefix

        if raw == "fetch":
            self.facts.contract_endpoints.append(
                ContractEndpoint(
                    protocol="http",
                    role="client",
                    method="ANY",
                    path=clean_path,
                    symbol=sym_qn,
                    file=self.file,
                    line=ln,
                )
            )
            return

        if "." not in raw:
            return
        recv, verb = raw.rsplit(".", 1)
        verb_lower = verb.lower()
        if verb_lower not in _TS_HTTP_VERBS:
            return
        recv_head = recv.split(".", 1)[0].lower()
        if recv_head in _TS_SERVER_RECEIVERS:
            role = "server"
        elif recv_head in _TS_CLIENT_RECEIVERS:
            role = "client"
        else:
            return
        self.facts.contract_endpoints.append(
            ContractEndpoint(
                protocol="http",
                role=role,
                method=verb_lower.upper(),
                path=clean_path,
                symbol=sym_qn,
                file=self.file,
                line=ln,
            )
        )

    def _visit_node(self, node: tree_sitter.Node) -> None:
        ntype = node.type
        if ntype == "import_statement":
            self._record_import(node)
            return
        if ntype == "export_statement":
            self._record_export(node)
            return
        if ntype in (
            "function_declaration",
            "generator_function_declaration",
            "class_declaration",
            "abstract_class_declaration",
            "interface_declaration",
            "type_alias_declaration",
            "lexical_declaration",
            "variable_declaration",
        ):
            self._visit_declaration(node)
            return
        if ntype in ("assignment_expression", "augmented_assignment_expression"):
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is not None:
                if not self._record_ts_env_node(left, access_kind="write"):
                    if self._scope_stack:
                        root_var: str | None = None
                        if left.type == "identifier":
                            root_var = _node_text(left, self.src_bytes)
                        elif left.type in ("member_expression", "subscript_expression"):
                            obj = left.child_by_field_name("object")
                            if obj is not None and obj.type == "identifier":
                                root_var = _node_text(obj, self.src_bytes)
                        if root_var and root_var in self._module_globals:
                            ln = _line_of(node)
                            self.facts.state_accesses.append(
                                StateAccess(
                                    symbol_name=root_var,
                                    file=self.file,
                                    line=ln,
                                    enclosing_function=self._current_scope,
                                    access_kind="mutated_global",
                                    snippet=snippet_at(self._lines, ln),
                                )
                            )
                    self._visit_node(left)
            if right is not None:
                self._visit_node(right)
            return
        if ntype in ("member_expression", "subscript_expression"):
            if self._record_ts_env_node(node, access_kind="read"):
                return
            self._visit_children(node)
            return
        if ntype == "call_expression":
            fn = node.child_by_field_name("function")
            if fn is not None:
                raw = _extract_callee_name(fn, self.src_bytes)
                if raw:
                    receiver_type = ""
                    if "." in raw and not raw.startswith(("this.", "super.")):
                        head = raw.split(".", 1)[0]
                        receiver_type = self._current_locals.get(head, "")
                    ln = _line_of(node)
                    self.facts.calls.append(
                        CallSite(
                            raw_name=raw,
                            file=self.file,
                            line=ln,
                            enclosing_function=self._current_scope,
                            snippet=snippet_at(self._lines, ln),
                            receiver_type=receiver_type,
                        )
                    )
                    if self._scope_stack and "." in raw:
                        head, method = raw.split(".", 1)
                        if (
                            "." not in method
                            and head in self._module_globals
                            and method in _TS_MUTATING_METHODS
                        ):
                            self.facts.state_accesses.append(
                                StateAccess(
                                    symbol_name=head,
                                    file=self.file,
                                    line=ln,
                                    enclosing_function=self._current_scope,
                                    access_kind="mutated_global",
                                    snippet=snippet_at(self._lines, ln),
                                )
                            )
                    self._record_ts_endpoint_call(raw, node, ln)
            self._visit_children(node)
            return
        if ntype == "new_expression":
            ctor = node.child_by_field_name("constructor")
            if ctor is not None:
                raw = _extract_callee_name(ctor, self.src_bytes)
                if raw:
                    ln = _line_of(node)
                    self.facts.calls.append(
                        CallSite(
                            raw_name=raw,
                            file=self.file,
                            line=ln,
                            enclosing_function=self._current_scope,
                            snippet=snippet_at(self._lines, ln),
                        )
                    )
            targs = node.child_by_field_name("type_arguments")
            self._record_type_refs(targs, _line_of(node))
            self._visit_children(node)
            return
        if ntype in ("jsx_opening_element", "jsx_self_closing_element"):
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                raw = _extract_callee_name(name_node, self.src_bytes)
                # Capitalized JSX tags represent components; lowercase tags are HTML elements.
                if raw and raw[0].isupper():
                    ln = _line_of(node)
                    self.facts.calls.append(
                        CallSite(
                            raw_name=raw,
                            file=self.file,
                            line=ln,
                            enclosing_function=self._current_scope,
                            snippet=snippet_at(self._lines, ln),
                        )
                    )
            self._visit_children(node)
            return
        self._visit_children(node)

    def _visit_children(self, node: tree_sitter.Node) -> None:
        for ch in node.children:
            self._visit_node(ch)


def parse_ts_source(posix: str, source: str, lines: list[str]) -> FileFacts:
    """Parse already-decoded TypeScript/TSX/JS/JSX source text into FileFacts."""
    # Parse .js with TSX grammar so React/CRA files with JSX in .js parse without errors.
    parser = _TSX_PARSER if posix.endswith((".tsx", ".jsx", ".js")) else _TS_PARSER
    tree = parser.parse(source.encode("utf-8"))
    mod_globals = _collect_ts_module_globals(tree.root_node, source.encode("utf-8"))
    extractor = _TsFactExtractor(posix, source, lines, module_globals=mod_globals)
    if tree.root_node.has_error:
        msg = f"syntax error in {posix} (partial TS parse)"
        print(f"[blastradius] warning: {msg}", file=sys.stderr)
        extractor.facts.warnings.append(msg)
    extractor._visit_node(tree.root_node)
    return extractor.facts


def parse_ts_file(filepath: Path, repo_root: Path) -> FileFacts:
    """Parse a TypeScript/TSX/JS/JSX file on disk via shared indexer guards."""
    return parse_file(filepath, repo_root)
