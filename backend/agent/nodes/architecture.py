"""/architecture: a module-level graph of the repo, built from the code graph and drawn by the frontend.

The graph itself is deterministic: modules, symbol counts and import/call edges are read straight from the
graph that indexing built, so they are reproducible and cannot be hallucinated. The only model call writes
the short prose summary shown above the graph, and the node falls back to a template if that call fails.

Aggregation:
1. Module identity. Many repos wrap their code in a layout directory (`src/requests/`), and grouping by
   the literal top-level directory would collapse such a repo into one node. So the "root" is found by
   descending while a single directory holds at least 80% of the symbols. A module is then the first path
   segment below that root (a directory, or a file's stem); files outside the root keep their own top-level
   segment. If that gives fewer than 6 modules (a monorepo's backend/ + frontend/), the largest directory
   module is split into its children until it does. Test files are excluded.
2. Nodes: at most 15. Entry-point modules are always kept, then the largest by symbol count.
3. Edges: imports between kept modules, plus cross-module resolved calls seen at least twice where the pair
   has no import edge already. Heaviest 40 kept.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from agent.nodes.retrieval import TEST_PATH
from agent.state import AgentState
from core.exceptions import LLMError, RepoNotIndexedError
from core.llm import chat
from core.logging import get_logger
from storage.graph_db import GraphDB

logger = get_logger("agent.architecture")

MAX_NODES = 15
MAX_EDGES = 40
MAX_FILES_PER_NODE = 100
MIN_CALLS_PER_EDGE = 2
MIN_MODULES = 6
ROOT_DOMINANCE = 0.8
SUMMARY_MAX_WORDS = 100

ENTRY_NAMES = {"main", "app", "server", "wsgi", "asgi"}
_STORAGE_TOKENS = {"db", "repo", "repos", "store", "stores"}
_STORAGE_STEMS = ("database", "storage", "repositor", "cache", "model", "schema")
_UTILITY_PREFIXES = ("util", "helper", "common", "shared", "config", "setting", "constant", "core")


@dataclass
class Edge:
    source: str
    target: str
    kind: str  # "import" | "call"
    count: int


@dataclass
class Architecture:
    repo_full_name: str
    root: str
    modules: dict[str, int]  # every non-test module -> symbol count
    files: dict[str, list[str]]  # module -> its source files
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


def classify(module: str, symbol_count: int) -> str:
    """entry / storage / utility / core, from the module's own name. Matching is per name token so that
    `feedback` is not "db" and `reporter` is not "repo"."""
    leaf = module.rsplit("/", 1)[-1].lower()
    tokens = [t for t in re.split(r"[^a-z0-9]+", leaf) if t]
    if leaf in ENTRY_NAMES or ("main" in leaf and symbol_count < 5):
        return "entry"
    if any(t in _STORAGE_TOKENS or t.endswith("db") or any(s in t for s in _STORAGE_STEMS) for t in tokens):
        return "storage"
    if any(t.startswith(_UTILITY_PREFIXES) for t in tokens):
        return "utility"
    return "core"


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
    files: dict[str, list[str]] = defaultdict(list)
    for path, n in source_files.items():
        modules[module_of[path]] += n
        files[module_of[path]].append(path)

    by_size = sorted(modules, key=lambda m: (-modules[m], m))
    entries = [m for m in by_size if classify(m, modules[m]) == "entry"]
    selected = (entries + [m for m in by_size if m not in entries])[:MAX_NODES]
    selected.sort(key=lambda m: (-modules[m], m))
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

    edges = [Edge(s, t, "import", c) for (s, t), c in imports.items()]
    edges += [Edge(s, t, "call", c) for (s, t), c in calls.items() if c >= MIN_CALLS_PER_EDGE and (s, t) not in imports]
    edges.sort(key=lambda e: (-e.count, e.kind, e.source, e.target))
    return Architecture(repo_full_name, root, dict(modules), {m: sorted(f) for m, f in files.items()}, selected,
                        edges[:MAX_EDGES])


def _node_ids(names: list[str]) -> dict[str, str]:
    ids: dict[str, str] = {}
    used: set[str] = set()
    for name in names:
        base = re.sub(r"[^A-Za-z0-9_]", "_", name) or "module"
        candidate, n = base, 2
        while candidate in used:
            candidate, n = f"{base}_{n}", n + 1
        used.add(candidate)
        ids[name] = candidate
    return ids


def to_graph(arch: Architecture) -> dict[str, Any]:
    ids = _node_ids(arch.selected)
    return {
        "nodes": [
            {
                "id": ids[name],
                "label": name,
                "symbol_count": arch.modules[name],
                "files": arch.files[name][:MAX_FILES_PER_NODE],
                "module_type": classify(name, arch.modules[name]),
            }
            for name in arch.selected
        ],
        "edges": [
            {"source": ids[e.source], "target": ids[e.target], "type": e.kind, "count": e.count}
            for e in arch.edges
        ],
        "repo_full_name": arch.repo_full_name,
        "total_symbols": arch.total_symbols,
        "total_modules": len(arch.modules),
    }


def _template_summary(graph: dict[str, Any]) -> str:
    """Used when the model is unavailable: still accurate, just plainer."""
    labels = {n["id"]: n["label"] for n in graph["nodes"]}
    in_degree = Counter(e["target"] for e in graph["edges"] if e["type"] == "import")
    largest = graph["nodes"][0]
    text = (f"This codebase has {graph['total_modules']} modules with {graph['total_symbols']} symbols; "
            f"the {len(graph['nodes'])} largest are shown. The biggest is {largest['label']} "
            f"({largest['symbol_count']} symbols).")
    if in_degree:
        hub, count = in_degree.most_common(1)[0]
        text += f" The most depended-upon module is {labels[hub]}, imported by {count} others."
    return text


def _limit_words(text: str, limit: int) -> str:
    words = text.split()
    if len(words) <= limit:
        return text.strip()
    clipped = " ".join(words[:limit])
    end = max(clipped.rfind(". "), clipped.rfind("! "), clipped.rfind("? "))
    return clipped[:end + 1] if end > 0 else clipped.rstrip(",;:") + "…"


async def summarize(graph: dict[str, Any]) -> str:
    """The node's one model call: a short paragraph describing what the graph shows."""
    labels = {n["id"]: n["label"] for n in graph["nodes"]}
    facts = {
        "repo": graph["repo_full_name"],
        "total_modules": graph["total_modules"],
        "total_symbols": graph["total_symbols"],
        "modules": [{"name": n["label"], "type": n["module_type"], "symbols": n["symbol_count"]} for n in graph["nodes"]],
        "edges": [f"{labels[e['source']]} {e['type']}s {labels[e['target']]} ({e['count']})" for e in graph["edges"][:25]],
    }
    try:
        text = await chat(
            [
                {"role": "system", "content": (
                    "You describe a codebase's module structure for a developer, using only the graph data given. "
                    f"Write one plain paragraph under {SUMMARY_MAX_WORDS} words: what the entry points wire together, "
                    "which modules are most depended upon, and any tight clusters. No lists, headings or markdown."
                )},
                {"role": "user", "content": json.dumps(facts)},
            ],
            fast=True,
            temperature=0.2,
            max_tokens=500,
        )
    except LLMError as exc:
        logger.warning("architecture summary fell back to template", extra={"error": str(exc)})
        return _template_summary(graph)
    text = text.strip()
    return _limit_words(text, SUMMARY_MAX_WORDS) if text else _template_summary(graph)


async def architecture_node(state: AgentState) -> dict[str, Any]:
    repo = state["repo_full_name"]
    try:
        async with GraphDB.open(repo) as graph_db:
            arch = build_architecture(
                repo,
                await graph_db.symbols_per_file(),
                await graph_db.all_import_edges(),
                await graph_db.resolved_calls_per_file_pair(),
            )
    except RepoNotIndexedError:
        return {"final_answer": f"{repo} has no code graph yet. Index it first, then ask again.", "citations": []}
    if not arch.selected:
        return {"final_answer": f"The code graph for {repo} has no non-test symbols to draw.", "citations": []}
    graph = to_graph(arch)
    logger.info("architecture built", extra={"root": arch.root, "modules": len(arch.modules),
                                             "shown": len(arch.selected), "edges": len(arch.edges)})
    return {
        "final_answer": await summarize(graph),
        "citations": [],
        "visualization": {"type": "architecture_graph", "data": graph},
    }
