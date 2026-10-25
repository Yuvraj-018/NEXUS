"""/architecture: a module-level diagram of the repo, built deterministically from the code graph.

No LLM is involved. Everything shown (modules, symbol counts, import and call edges) is read straight from
the graph that indexing built, so the diagram is reproducible, instant and costs no quota. A model could
only add hallucinated structure.

Aggregation:
1. Module identity. Many repos wrap their code in a layout directory (`src/requests/`), and grouping by
   the literal top-level directory would collapse such a repo into one node. So the "root" is found by
   descending while a single directory holds at least 80% of the symbols. A module is then the first path
   segment below that root (a directory, or a file's stem); files outside the root keep their own top-level
   segment. If that gives fewer than 6 modules (a monorepo's backend/ + frontend/), the largest directory
   module is split into its children until it does. Test files are excluded.
2. Nodes: the 30 modules with the most symbols.
3. Edges: imports between selected modules, plus cross-module resolved calls seen at least twice, where the
   pair has no import edge already. Heaviest 60 kept.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from agent.nodes.retrieval import TEST_PATH
from agent.state import AgentState
from core.exceptions import RepoNotIndexedError
from core.logging import get_logger
from storage.graph_db import GraphDB

logger = get_logger("agent.architecture")

MAX_NODES = 30
MAX_EDGES = 60
MIN_CALLS_PER_EDGE = 2
MIN_MODULES = 6
ROOT_DOMINANCE = 0.8
# Words Mermaid treats as syntax inside a flowchart; a module with one of these names needs a different ID.
_MERMAID_RESERVED = {"end", "graph", "subgraph", "flowchart", "style", "class", "classdef", "click",
                     "linkstyle", "default", "direction", "call", "href", "interpolate"}


@dataclass
class Edge:
    source: str
    target: str
    kind: str  # "imports" | "calls"
    weight: int


@dataclass
class Architecture:
    repo_full_name: str
    root: str
    modules: dict[str, int]  # every non-test module -> symbol count
    selected: list[str]
    edges: list[Edge] = field(default_factory=list)

    @property
    def total_symbols(self) -> int:
        return sum(self.modules.values())


def find_root(symbols_per_file: dict[str, int]) -> str:
    prefix = ""
    while True:
        under = {p: n for p, n in symbols_per_file.items() if p.startswith(prefix)}
        total = sum(under.values())
        directories: Counter[str] = Counter()
        for path, n in under.items():
            rest = path[len(prefix):]
            if "/" in rest:
                directories[rest.split("/", 1)[0]] += n
        if not directories or total == 0:
            return prefix
        name, count = directories.most_common(1)[0]
        if count / total < ROOT_DOMINANCE:
            return prefix
        prefix += f"{name}/"


def _relative_parts(path: str, root: str) -> list[str]:
    rest = path[len(root):] if path.startswith(root) else path
    return rest.split("/")


def _group_key(parts: list[str], depth: int, root: str) -> str:
    """The module a file belongs to when grouping `depth` segments deep: a directory or a file's stem."""
    if len(parts) > depth:
        return "/".join(parts[:depth])
    stem = PurePosixPath(parts[-1]).stem
    if stem == "__init__":
        # A package's own __init__ belongs to the package: its directory, or the root's name at top level.
        return "/".join(parts[:-1]) or (root.rstrip("/").rsplit("/", 1)[-1] if root else stem)
    return "/".join([*parts[:-1], stem])


def assign_modules(files: list[str], root: str) -> dict[str, str]:
    """file path → module key. Starts one level below the root; while that yields fewer than MIN_MODULES,
    the largest directory module is split into its children (a monorepo's backend/ and frontend/ alone
    say nothing about its architecture)."""
    depth_of: dict[str, int] = {}
    assignment = {f: _group_key(_relative_parts(f, root), 1, root) for f in files}
    for key in assignment.values():
        depth_of.setdefault(key, 1)
    while len(set(assignment.values())) < MIN_MODULES:
        sizes = Counter(assignment.values())
        splittable = [k for k in sizes if any(
            assignment[f] == k and len(_relative_parts(f, root)) > depth_of[k] for f in files)]
        if not splittable:
            break
        target = max(splittable, key=lambda k: (sizes[k], k))
        for f in files:
            if assignment[f] == target:
                key = _group_key(_relative_parts(f, root), depth_of[target] + 1, root)
                assignment[f] = key
                depth_of[key] = depth_of[target] + 1
    return assignment


def import_targets(module: str, imported_symbols: str, root_parts: set[str], selected: list[str],
                   importer: str) -> set[str]:
    """Map an import statement to the selected modules it refers to (Python dotted, relative, or JS paths).

    A module matches when the import path starts with a trailing part of the module's key, so
    `agent.state` reaches `backend/agent` and `requests.models` reaches `models`.
    """
    cleaned = module.strip()
    if cleaned.startswith("@/"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("./")
    if "/" not in cleaned:
        cleaned = cleaned.replace(".", "/")
    parts = [segment for segment in cleaned.split("/") if segment]
    if parts:
        parts[-1] = PurePosixPath(parts[-1]).stem  # "./auth.js" → "auth"
    while parts and parts[0] in root_parts:
        parts.pop(0)
    # `from . import utils` or `from requests import sessions`: the imported names are the modules.
    candidates = [parts] if parts else [[n.strip()] for n in imported_symbols.split(",") if n.strip()]
    importer_top = importer.split("/", 1)[0]
    targets: set[str] = set()
    for path in candidates:
        best: tuple[int, bool, str] | None = None
        for key in selected:
            segments = key.split("/")
            for start in range(len(segments)):
                tail = segments[start:]
                if path[:len(tail)] == tail:
                    rank = (len(tail), segments[0] == importer_top, key)
                    best = max(best, rank) if best else rank
                    break
        if best:
            targets.add(best[2])
    return targets


def build_architecture(
    repo_full_name: str,
    symbols_per_file: dict[str, int],
    import_edges: list[dict[str, Any]],
    calls_per_file_pair: list[tuple[str, str, int]],
) -> Architecture:
    source_files = {p: n for p, n in symbols_per_file.items() if not TEST_PATH.search(p)}
    root = find_root(source_files)
    module_of = assign_modules(list(source_files), root)
    modules: Counter[str] = Counter()
    for path, n in source_files.items():
        modules[module_of[path]] += n
    selected = [name for name, _ in sorted(modules.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_NODES]]
    chosen = set(selected)
    root_parts = set(root.strip("/").split("/")) if root else set()

    imports: Counter[tuple[str, str]] = Counter()
    for edge in import_edges:
        source = module_of.get(edge["importer_file"])
        if source not in chosen:
            continue
        for target in import_targets(edge["imported_module"], edge["imported_symbols"] or "", root_parts, selected, source):
            if target != source:
                imports[(source, target)] += 1

    calls: Counter[tuple[str, str]] = Counter()
    for caller_file, callee_file, n in calls_per_file_pair:
        source, target = module_of.get(caller_file), module_of.get(callee_file)
        if source and target and source != target and source in chosen and target in chosen:
            calls[(source, target)] += n

    edges = [Edge(s, t, "imports", w) for (s, t), w in imports.items()]
    edges += [Edge(s, t, "calls", w) for (s, t), w in calls.items() if w >= MIN_CALLS_PER_EDGE and (s, t) not in imports]
    edges.sort(key=lambda e: (-e.weight, e.kind, e.source, e.target))
    return Architecture(repo_full_name, root, dict(modules), selected, edges[:MAX_EDGES])


def _node_ids(names: list[str]) -> dict[str, str]:
    ids: dict[str, str] = {}
    used: set[str] = set()
    for name in names:
        base = re.sub(r"[^A-Za-z0-9_]", "_", name) or "module"
        if base[0].isdigit() or base.lower() in _MERMAID_RESERVED:
            base = f"mod_{base}"
        candidate, n = base, 2
        while candidate in used:
            candidate, n = f"{base}_{n}", n + 1
        used.add(candidate)
        ids[name] = candidate
    return ids


def to_mermaid(arch: Architecture) -> str:
    ids = _node_ids(arch.selected)
    lines = ["flowchart TD", f"    %% Architecture: {arch.repo_full_name}"]
    for name in arch.selected:
        label = name.replace('"', "#quot;")
        count = arch.modules[name]
        lines.append(f'    {ids[name]}["{label}<br/>({count} symbol{"s" if count != 1 else ""})"]')
    if arch.edges:
        lines.append("")
    for edge in arch.edges:
        # Line style carries the kind (solid = imports, dotted = calls). Labelling every import edge
        # "imports" adds dozens of identical labels and turns a 60-edge graph into a hairball; only the
        # call edges carry a label, because their count is information.
        if edge.kind == "imports":
            lines.append(f"    {ids[edge.source]} --> {ids[edge.target]}")
        else:
            lines.append(f"    {ids[edge.source]} -.->|{edge.weight} calls| {ids[edge.target]}")
    return "\n".join(lines)


def render_answer(arch: Architecture) -> str:
    repo_name = arch.repo_full_name.split("/", 1)[-1]
    import_count = sum(1 for e in arch.edges if e.kind == "imports")
    call_count = sum(1 for e in arch.edges if e.kind == "calls")
    shown = len(arch.selected)
    scope = "" if shown == len(arch.modules) else f" The {shown} largest are shown."
    return (
        f"Here is the architecture of {repo_name} ({arch.total_symbols} symbols across "
        f"{len(arch.modules)} modules):{scope}\n\n"
        f"```mermaid\n{to_mermaid(arch)}\n```\n\n"
        # Code spans: names like `__version__` or `_types` would otherwise be read as Markdown emphasis.
        f"Modules shown: {', '.join(f'`{name}`' for name in arch.selected)}\n\n"
        f"Edges: {import_count} import relationships, {call_count} call relationships "
        f"(solid arrows are imports, dotted arrows are cross-module calls)"
    )


async def architecture_node(state: AgentState) -> dict[str, Any]:
    repo = state["repo_full_name"]
    try:
        async with GraphDB.open(repo) as graph:
            arch = build_architecture(
                repo,
                await graph.symbols_per_file(),
                await graph.all_import_edges(),
                await graph.resolved_calls_per_file_pair(),
            )
    except RepoNotIndexedError:
        return {"final_answer": f"{repo} has no code graph yet. Index it first, then ask again.", "citations": []}
    if not arch.selected:
        return {"final_answer": f"The code graph for {repo} has no non-test symbols to draw.", "citations": []}
    logger.info("architecture built", extra={"root": arch.root, "modules": len(arch.modules),
                                             "shown": len(arch.selected), "edges": len(arch.edges)})
    return {"final_answer": render_answer(arch), "citations": []}
