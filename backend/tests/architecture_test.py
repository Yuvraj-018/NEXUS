"""/architecture tests against the live code graphs.

Run inside the backend container:  docker compose exec backend python -m tests.architecture_test
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import agent.nodes.architecture as architecture_module
from agent.graph import initial_state, run_query
from agent.nodes.architecture import MAX_EDGES, MAX_NODES, build_architecture, classify, find_root, to_graph
from agent.nodes.intent_router import intent_router
from agent.nodes.retrieval import TEST_PATH
from core.exceptions import LLMError
from indexing.cloner import checkout_dir
from storage.chromadb_client import VectorStore
from storage.graph_db import GraphDB

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))


def on_disk(checkout: Path, root: str, label: str) -> bool:
    """A module label must be a real directory, a real file's stem, or the package that root names."""
    for base in (checkout / root, checkout):
        target = base / label
        if target.is_dir() or any(p.is_file() and p.stem == target.name for p in target.parent.glob("*")):
            return True
    return bool(root) and label == root.rstrip("/").rsplit("/", 1)[-1]


async def root_of(repo: str) -> str:
    async with GraphDB.open(repo) as graph:
        return find_root({p: n for p, n in (await graph.symbols_per_file()).items() if not TEST_PATH.search(p)})


def graph_checks(prefix: str, graph: dict, checkout: Path, root: str) -> None:
    nodes, edges = graph["nodes"], graph["edges"]
    ids = {n["id"] for n in nodes}
    missing = [n["label"] for n in nodes if not on_disk(checkout, root, n["label"])]
    check(f"{prefix}: every node is a real directory or file", not missing, f"unmatched: {missing}" if missing else "")
    dangling = [e for e in edges if e["source"] not in ids or e["target"] not in ids]
    check(f"{prefix}: every edge source/target is a node", not dangling, f"{len(edges)} edges")
    check(f"{prefix}: at most {MAX_EDGES} edges, typed import/call",
          len(edges) <= MAX_EDGES and all(e["type"] in ("import", "call") for e in edges))
    check(f"{prefix}: every node has files and a module type",
          all(n["files"] and n["module_type"] in ("entry", "core", "storage", "utility") for n in nodes))


async def main() -> int:
    store = await VectorStore.connect()

    # 1. psf/requests through the whole agent.
    result = await run_query(store, "psf/requests", "/architecture")
    viz = result.get("visualization") or {}
    graph = viz.get("data") or {}
    nodes = graph.get("nodes", [])
    check("requests: visualization.type == architecture_graph", viz.get("type") == "architecture_graph")
    check(f"requests: 5–{MAX_NODES} nodes", 5 <= len(nodes) <= MAX_NODES, f"{len(nodes)} nodes")
    graph_checks("requests", graph, checkout_dir("psf", "requests"), await root_of("psf/requests"))
    answer = result["final_answer"]
    check("requests: answer is prose under 100 words, no diagram syntax, no citations",
          len(answer.split()) <= 100 and "```" not in answer and "flowchart" not in answer and result["citations"] == [],
          f"{len(answer.split())} words")

    # 2. The graph does not depend on the model: with the summary call failing, it still arrives.
    async def failing_chat(*_: object, **__: object) -> str:
        raise LLMError("model unavailable (test)")

    real_chat = architecture_module.chat
    architecture_module.chat = failing_chat  # type: ignore[assignment]
    try:
        degraded = await run_query(store, "psf/requests", "/arch")
    finally:
        architecture_module.chat = real_chat
    check("requests: model down → same graph, template summary",
          degraded.get("visualization", {}).get("data", {}).get("nodes") == nodes and "modules" in degraded["final_answer"],
          degraded["final_answer"][:90])

    # 3. Small repos: nothing dropped.
    async with GraphDB.open("pallets/itsdangerous") as g:
        arch = build_architecture("pallets/itsdangerous", await g.symbols_per_file(), await g.all_import_edges(),
                                  await g.resolved_calls_per_file_pair())
    check("itsdangerous: all modules appear (9 < 15)", len(arch.selected) == len(arch.modules), f"{len(arch.selected)}/{len(arch.modules)}")
    synthetic = build_architecture(
        "test/tiny",
        {"tiny/main.py": 3, "tiny/db.py": 6, "tiny/core.py": 9, "tiny/auth.py": 12, "tiny/views.py": 4, "tests/test_auth.py": 20},
        [{"importer_file": "tiny/main.py", "imported_module": ".auth", "imported_symbols": "login"},
         {"importer_file": "tiny/auth.py", "imported_module": "tiny.db", "imported_symbols": ""}],
        [],
    )
    tiny = to_graph(synthetic)
    check("tiny repo (<8 modules): all 5 appear, tests excluded, types assigned",
          sorted(n["label"] for n in tiny["nodes"]) == ["auth", "core", "db", "main", "views"]
          and {n["label"]: n["module_type"] for n in tiny["nodes"]} == {"auth": "core", "core": "utility", "db": "storage", "main": "entry", "views": "core"}
          and len(tiny["edges"]) == 2,
          str([(n["label"], n["module_type"]) for n in tiny["nodes"]]))

    # 4. NEXUS (monorepo) stays within the cap.
    nexus = (await run_query(store, "Yuvraj-018/NEXUS", "/architecture"))["visualization"]["data"]
    graph_checks("NEXUS", nexus, checkout_dir("Yuvraj-018", "NEXUS"), await root_of("Yuvraj-018/NEXUS"))
    check(f"NEXUS: ≤ {MAX_NODES} nodes, entry module kept",
          len(nexus["nodes"]) <= MAX_NODES and any(n["module_type"] == "entry" for n in nexus["nodes"]),
          str([n["label"] for n in nexus["nodes"]]))

    # 5. Classification by name token.
    cases = {"main": "entry", "backend/main": "entry", "app": "entry", "storage": "storage", "models": "storage",
             "graph_db": "storage", "core": "utility", "_internal_utils": "utility", "config": "utility",
             "feedback": "core", "reporter": "core", "sessions": "core"}
    wrong = {name: classify(name, 10) for name, want in cases.items() if classify(name, 10) != want}
    check("classification: entry/storage/utility/core by name token", not wrong, f"wrong: {wrong}" if wrong else "")

    # 6. Ordinary questions are untouched.
    normal = await run_query(store, "psf/requests", "What does the Session class do?")
    check("normal query → no visualization, has citations",
          normal.get("visualization") is None and len(normal["citations"]) > 0, f"{len(normal['citations'])} citations")

    # 7. Intent routing.
    for query, want_architecture in [("/architecture", True), ("show me the architecture", True),
                                     ("draw the architecture diagram", True), ("how is auth structured?", False)]:
        intent = (await intent_router(initial_state("psf/requests", query)))["intent"]
        check(f"intent: {query!r} → {intent}", (intent == "architecture") == want_architecture)

    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}{' — ' + detail if detail else ''}")
    passed = sum(ok for _, ok, _ in results)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
