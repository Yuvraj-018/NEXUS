from __future__ import annotations

from collections import defaultdict
from typing import Any

from core.logging import get_logger
from indexing.chunker import CodeChunk, ImportInfo
from storage.graph_db import GraphDB

logger = get_logger("indexing.graph_builder")


def _module_path_hints(module: str) -> list[str]:
    """'pkg.sub.mod' / '../lib/mod' / 'github.com/x/pkg' -> path fragments a defining file may contain."""
    cleaned = module.strip("./").replace("\\", "/")
    dotted = cleaned.replace(".", "/") if "/" not in cleaned else cleaned
    return [h for h in {cleaned, dotted, dotted.rsplit("/", 1)[-1]} if h]


def _path_matches(file_path: str, hint: str) -> bool:
    """Segment-aware match so module 'os' matches 'os.py' or 'os/__init__.py' but not 'pos/util.py'."""
    stem = "/" + file_path.rsplit(".", 1)[0]
    return stem.endswith("/" + hint) or f"/{hint}/" in stem + "/"


def _pick_callee(
    candidates: list[dict[str, Any]],
    caller_file: str,
    callee_name: str,
    is_member: bool,
    imports: list[dict[str, Any]],
) -> str | None:
    """Resolve a call name to one symbol, preferring lexical proximity, then explicit imports.

    `obj.name()` prefers methods and `name()` prefers free functions/classes, falling back to all
    candidates when the preferred kind does not exist (e.g. implicit `this` calls in Java).
    Ambiguous names that no rule can disambiguate stay unresolved rather than guessed.
    """
    preferred = [c for c in candidates if (c["parent_class"] is not None) == is_member]
    candidates = preferred or candidates

    def first_part(group: list[dict[str, Any]]) -> str:
        return min(group, key=lambda s: s["start_line"] or 0)["id"]

    def by_definition(group: list[dict[str, Any]]) -> dict[tuple[str, str | None], list[dict[str, Any]]]:
        grouped: dict[tuple[str, str | None], list[dict[str, Any]]] = defaultdict(list)
        for s in group:
            grouped[(s["file_path"], s["parent_class"])].append(s)
        return grouped

    same_file = [c for c in candidates if c["file_path"] == caller_file]
    if same_file and len(by_definition(same_file)) == 1:
        return first_part(same_file)

    imported_hints = [
        hint
        for imp in imports
        if callee_name in (imp["imported_symbols"] or "").split(",") or not imp["imported_symbols"]
        for hint in _module_path_hints(imp["imported_module"])
    ]
    via_import = [c for c in candidates if any(_path_matches(c["file_path"], h) for h in imported_hints)]
    if via_import and len(by_definition(via_import)) == 1:
        return first_part(via_import)

    groups = by_definition(candidates)
    if len(groups) == 1:
        return first_part(candidates)
    return None


async def build_graph(
    graph: GraphDB, chunks: list[CodeChunk], imports_by_file: dict[str, list[ImportInfo]]
) -> dict[str, int]:
    symbols = [
        (c.chunk_id, c.symbol, c.name, c.node_type, c.file_path, c.start_line, c.end_line, c.parent_class)
        for c in chunks
    ]
    call_edges = [(c.chunk_id, callee, int(callee in c.member_calls)) for c in chunks for callee in c.calls]
    import_edges = [
        (file_path, imp.module, ",".join(imp.symbols))
        for file_path, imports in imports_by_file.items()
        for imp in imports
        if imp.module
    ]
    await graph.replace_all(symbols, call_edges, import_edges)
    resolved = await resolve_call_edges(graph)
    counts = await graph.counts()
    logger.info("code graph built", extra={**counts, "resolved_now": resolved})
    return counts


async def resolve_call_edges(graph: GraphDB) -> int:
    """Second pass: map each callee_name to a concrete symbol id once every symbol is known."""
    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in await graph.all_symbols():
        if s["node_type"] != "module_level":
            by_name[s["name"]].append(s)

    imports_by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for imp in await graph.all_import_edges():
        imports_by_file[imp["importer_file"]].append(imp)

    resolutions: list[tuple[str, str, str]] = []
    for edge in await graph.all_call_edges():
        candidates = by_name.get(edge["callee_name"])
        if not candidates:
            continue
        callee_id = _pick_callee(
            candidates, edge["caller_file"], edge["callee_name"], bool(edge["is_member"]),
            imports_by_file[edge["caller_file"]],
        )
        if callee_id is not None:
            resolutions.append((callee_id, edge["caller_id"], edge["callee_name"]))
    await graph.set_callee_ids(resolutions)
    return len(resolutions)
