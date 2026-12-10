"""Check changed lines against the predicted edit scope."""

from pathlib import Path
from typing import Any

from blastradius.cache import load_pre_edit_snapshot
from blastradius.graph import BlastGraph
from blastradius.indexer import FileFacts, parse_file


def _import_lines_for_facts(facts: FileFacts | None, file_path: Path | None = None) -> set[int]:
    """Return line numbers occupied by import statements (including multi-line blocks)."""
    lines_set: set[int] = set()
    if facts is not None:
        for imp in facts.imports:
            lines_set.add(imp.line)
    if file_path is not None and file_path.is_file():
        try:
            text_lines = (
                file_path.read_text(encoding="utf-8-sig")
                .replace("\r\n", "\n")
                .replace("\r", "\n")
                .splitlines()
            )
            in_delim = 0
            for idx, line in enumerate(text_lines, start=1):
                stripped = line.strip()
                if in_delim > 0:
                    lines_set.add(idx)
                    in_delim += stripped.count("(") + stripped.count("{")
                    in_delim -= stripped.count(")") + stripped.count("}")
                    in_delim = max(0, in_delim)
                elif idx in lines_set or stripped.startswith(("import ", "from ")):
                    lines_set.add(idx)
                    delta = (
                        stripped.count("(")
                        + stripped.count("{")
                        - stripped.count(")")
                        - stripped.count("}")
                    )
                    if delta > 0:
                        in_delim = delta
        except (OSError, UnicodeDecodeError):
            pass
    return lines_set


def check_diff_containment(
    diff_hunks: list[Any],
    targets: list[tuple[str, list[int]]],
    graph: BlastGraph,
    repo_root: Path,
    checked_files: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Flag edits modifying >15 non-import lines outside targeted spans or sibling symbols."""
    target_map = dict(targets)
    warnings: list[dict[str, Any]] = []

    for hunk in diff_hunks:
        fpath = hunk.file
        if fpath not in target_map:
            continue
        snap = load_pre_edit_snapshot(repo_root, fpath)
        pre_facts: FileFacts | None = snap["facts"] if snap else graph._file_facts.get(fpath)
        edit_scope = snap.get("edit_scope") if snap else None

        allowed_spans: list[tuple[int, int]] = []
        target_symbols: set[str] = set()
        if isinstance(edit_scope, dict) and isinstance(edit_scope.get("editable_line_span"), list):
            span = edit_scope["editable_line_span"]
            if len(span) == 2:
                allowed_spans.append((int(span[0]), int(span[1])))
            if isinstance(edit_scope.get("target_symbol"), str):
                target_symbols.add(edit_scope["target_symbol"])
        elif pre_facts is not None:
            tlines = target_map[fpath]
            for defn in pre_facts.definitions:
                if defn.kind != "module" and any(
                    defn.line_start <= ln <= defn.line_end for ln in tlines
                ):
                    allowed_spans.append((defn.line_start, defn.line_end))
                    target_symbols.add(defn.qualified_name)

        if not allowed_spans:
            continue

        if checked_files is not None:
            checked_files.add(fpath)
        disk_file = repo_root / fpath
        import_lines = _import_lines_for_facts(pre_facts, disk_file)
        out_of_scope = [
            ln
            for ln in hunk.lines
            if ln not in import_lines and not any(s <= ln <= e for s, e in allowed_spans)
        ]
        if not out_of_scope:
            continue

        unrelated_touched: list[str] = []
        post_facts = parse_file(disk_file, repo_root) if disk_file.is_file() else pre_facts
        for facts_src in (pre_facts, post_facts):
            if facts_src is None:
                continue
            for defn in facts_src.definitions:
                if defn.kind == "module" or defn.qualified_name in target_symbols:
                    continue
                if any(defn.line_start <= ln <= defn.line_end for ln in out_of_scope):
                    if defn.qualified_name not in unrelated_touched:
                        unrelated_touched.append(defn.qualified_name)

        if len(out_of_scope) > 15 or unrelated_touched:
            warnings.append({
                "file": fpath,
                "out_of_scope_lines": sorted(out_of_scope),
                "unrelated_symbols_touched": sorted(unrelated_touched),
            })

    warnings.sort(key=lambda w: w["file"])
    return warnings
