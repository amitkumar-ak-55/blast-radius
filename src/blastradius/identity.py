"""Collision-safe internal declaration identity helpers.

External tool output keeps dotted qualified names for unique symbols. Internally,
graph nodes and resolved edges use a canonical key that includes the language,
repo-relative POSIX file, lexical qualified name, and a stable discriminator.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from blastradius.indexer import (
    Definition,
    FileFacts,
    language_for_file,
    module_path_for_file,
)

_DECL_PREFIX = "decl:"


def make_decl_key(
    language: str,
    file: str,
    qualified_name: str,
    discriminator: str,
) -> str:
    """Return a deterministic canonical key with no volatile line numbers."""
    payload = [language, file, qualified_name, discriminator]
    return _DECL_PREFIX + json.dumps(
        payload, ensure_ascii=True, separators=(",", ":")
    )


def synthetic_decl_key(name: str, file: str = "") -> str:
    """Return a canonical key for virtual hubs such as TABLE:users or Comp#prop."""
    if name.startswith("TABLE:"):
        discriminator = "table"
    elif "#" in name:
        discriminator = "slot"
    else:
        discriminator = "hub"
    return make_decl_key("synthetic", file, name, discriminator)


@dataclass(frozen=True)
class DeclRef:
    """A canonical declaration reference and its display metadata."""

    key: str
    language: str
    file: str
    qualified_name: str


class DeclarationIndex:
    """Build canonical keys for every module and lexical definition in a repo."""

    def __init__(self, file_facts: Mapping[str, FileFacts]) -> None:
        self.module_keys: dict[str, str] = {}
        self.by_file_qname: dict[tuple[str, str], str] = {}
        self.by_qname: dict[str, list[str]] = {}
        self.collisions: dict[str, list[str]] = {}
        self._refs: dict[str, DeclRef] = {}
        self._lazy_ref_nodes: dict[str, tuple[str, str]] | None = None
        self._keys_by_file_qname: dict[tuple[str, str], list[str]] = {}
        self._definitions_by_file: dict[str, list[tuple[Definition, str]]] = {}

        for posix_file in sorted(file_facts):
            facts = file_facts[posix_file]
            language = facts.language or language_for_file(posix_file)
            mod_qname = module_path_for_file(posix_file)
            mod_key = make_decl_key(language, posix_file, mod_qname, "module")
            self.module_keys[posix_file] = mod_key
            self._add(mod_key, language, posix_file, mod_qname)
            self.by_qname.setdefault(mod_qname, []).append(mod_key)

            grouped: dict[str, list[Definition]] = {}
            for defn in facts.definitions:
                grouped.setdefault(defn.qualified_name, []).append(defn)

            keys_by_qname: dict[str, list[str]] = {}
            for qname, defs in grouped.items():
                keys: list[str] = []
                for index, _defn in enumerate(defs):
                    base = "decl" if posix_file.endswith(".d.ts") else "impl"
                    discriminator = base if len(defs) == 1 else f"{base}:{index}"
                    key = make_decl_key(language, posix_file, qname, discriminator)
                    keys.append(key)
                    self._add(key, language, posix_file, qname)
                    self.by_file_qname.setdefault((posix_file, qname), key)
                    self.by_qname.setdefault(qname, []).append(key)
                keys_by_qname[qname] = keys
            self._keys_by_file_qname.update(
                {(posix_file, qname): keys for qname, keys in keys_by_qname.items()}
            )

            entries: list[tuple[Definition, str]] = []
            counters: dict[str, int] = {}
            for defn in facts.definitions:
                ordinal = counters.get(defn.qualified_name, 0)
                counters[defn.qualified_name] = ordinal + 1
                keys = keys_by_qname.get(defn.qualified_name, [])
                if ordinal < len(keys):
                    entries.append((defn, keys[ordinal]))
            self._definitions_by_file[posix_file] = entries

        for qname, keys in self.by_qname.items():
            files = sorted({self._refs[key].file for key in keys})
            if len(files) > 1:
                self.collisions[qname] = files

    def _add(self, key: str, language: str, file: str, qualified_name: str) -> None:
        self._refs[key] = DeclRef(
            key=key,
            language=language,
            file=file,
            qualified_name=qualified_name,
        )

    def key_for(self, file: str, qualified_name: str) -> str | None:
        """Return the canonical key for a file-scoped dotted name, if known."""
        if qualified_name.startswith("TABLE:"):
            return synthetic_decl_key(qualified_name)
        if "#" in qualified_name:
            return synthetic_decl_key(qualified_name, file)
        mod_key = self.module_keys.get(file)
        if mod_key is not None and qualified_name == module_path_for_file(file):
            return mod_key
        return self.by_file_qname.get((file, qualified_name))

    def all_keys(self, qualified_name: str) -> list[str]:
        """Return every canonical key sharing a dotted name, including modules."""
        return list(self.by_qname.get(qualified_name, []))

    def keys_for_file(self, file: str) -> list[tuple[Definition, str]]:
        """Return (definition, canonical key) pairs in lexical declaration order."""
        return list(self._definitions_by_file.get(file, []))

    def definition_keys(self, file: str, qualified_name: str) -> list[str]:
        """Return all canonical keys for repeated/overloaded declarations."""
        return list(self._keys_by_file_qname.get((file, qualified_name), []))

    def ref(self, key: str) -> DeclRef | None:
        """Return canonical reference metadata for a key."""
        cached = self._refs.get(key)
        if cached is not None:
            return cached
        if self._lazy_ref_nodes is not None:
            info = self._lazy_ref_nodes.get(key)
            if info is not None:
                file_path, disp = info
                lang = language_for_file(file_path) if file_path else "python"
                dr = DeclRef(key=key, language=lang, file=file_path, qualified_name=disp)
                self._refs[key] = dr
                return dr
        return None
