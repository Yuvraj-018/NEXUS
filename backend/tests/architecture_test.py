"""/architecture tests against the live code graphs.

Run inside the backend container:  docker compose exec backend python -m tests.architecture_test
Pass --dump to also print each generated diagram as JSON (used to check mermaid.parse in a browser).
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

import agent.nodes.intent_router as intent_router_module
import agent.nodes.reflection as reflection_module
import agent.nodes.retrieval as retrieval_module
import agent.nodes.synthesizer as synthesizer_module
from agent.graph import initial_state, run_query
from agent.nodes.architecture import MAX_NODES, find_root
from agent.nodes.intent_router import intent_router
from agent.nodes.retrieval import TEST_PATH
from indexing.cloner import checkout_dir
from storage.chromadb_client import VectorStore
from storage.graph_db import GraphDB

NODE_LINE = re.compile(r'^\s+(\w+)\["([^"<]+)<br/>\((\d+) symbols?\)"\]$', re.MULTILINE)
results: list[tuple[str, bool, str]] = []
dumps: dict[str, str] = {}


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))


def diagram_of(answer: str) -> str | None:
    match = re.search(r"```mermaid\n(.*?)\n```", answer, re.DOTALL)
    return match.group(1) if match else None


def on_disk(checkout: Path, root: str, label: str) -> bool:
    """A module label must be a real directory, a real file's stem, or the package that root names."""
    for base in (checkout / root, checkout):
        target = base / label
        if target.is_dir() or any(p.is_file() and p.stem == target.name for p in target.parent.glob("*")):
            return True
    return bool(root) and label == root.rstrip("/").rsplit("/", 1)[-1]


class LLMCalled(AssertionError):
    pass


def _forbidden(*_: object, **__: object) -> None:
    raise LLMCalled("an LLM or embedding call was made")


async def architecture_for(store: VectorStore, repo: str) -> tuple[str, list[tuple[str, str, int]], str]:
    result = await run_query(store, repo, "/architecture")
    diagram = diagram_of(result["final_answer"]) or ""
    dumps[repo] = diagram
    async with GraphDB.open(repo) as graph:
        root = find_root({p: n for p, n in (await graph.symbols_per_file()).items() if not TEST_PATH.search(p)})
    return result["final_answer"], NODE_LINE.findall(diagram), root


async def main() -> int:
    store = await VectorStore.connect()

    # Every LLM and embedding entry point the agent uses raises from here on, until the classification test.
    saved = (intent_router_module.chat_json, reflection_module.chat_json, synthesizer_module.chat_stream,
             retrieval_module.embed_queries)
    intent_router_module.chat_json = reflection_module.chat_json = _forbidden  # type: ignore[assignment]
    synthesizer_module.chat_stream = retrieval_module.embed_queries = _forbidden  # type: ignore[assignment]
    try:
        answer, nodes, root = await architecture_for(store, "psf/requests")
        check("psf/requests: /architecture completes with every LLM and embedding call disabled", True)
    except LLMCalled as exc:
        answer, nodes, root = "", [], ""
        check("psf/requests: /architecture completes with every LLM and embedding call disabled", False, str(exc))

    check("psf/requests: answer contains a mermaid code block", diagram_of(answer) is not None)
    check("psf/requests: node count between 5 and 30", 5 <= len(nodes) <= MAX_NODES, f"{len(nodes)} nodes, root '{root}'")
    checkout = checkout_dir("psf", "requests")
    missing = [label for _, label, _ in nodes if not on_disk(checkout, root, label)]
    check("psf/requests: every node is a real directory or file in the repo", not missing, f"unmatched: {missing}" if missing else "")
    check("psf/requests: no test modules in the diagram", not any("test" in label for _, label, _ in nodes))
    check("psf/requests: citations are empty for architecture answers",
          (await run_query(store, "psf/requests", "/arch"))["citations"] == [])

    answer, nodes, root = await architecture_for(store, "pallets/itsdangerous")
    header = re.search(r"\((\d+) symbols across (\d+) modules\)", answer)
    module_count = int(header.group(2)) if header else -1
    shown = answer.split("Modules shown: ", 1)[-1].split("\n", 1)[0].split(", ")
    check("itsdangerous: fewer than 10 modules, all shown with no padding",
          0 < module_count < 10 and len(nodes) == module_count == len(shown) and all(int(n) > 0 for *_, n in nodes),
          f"{module_count} modules, {len(nodes)} nodes: {[label for _, label, _ in nodes]}")

    _, nodes, root = await architecture_for(store, "Yuvraj-018/NEXUS")
    nexus_missing = [label for _, label, _ in nodes if not on_disk(checkout_dir("Yuvraj-018", "NEXUS"), root, label)]
    check("NEXUS (monorepo): splits backend/ into its packages, every node real",
          len(nodes) >= 6 and not nexus_missing, f"root '{root}', modules {[label for _, label, _ in nodes]}")

    (intent_router_module.chat_json, reflection_module.chat_json, synthesizer_module.chat_stream,
     retrieval_module.embed_queries) = saved

    expectations = [
        ("/architecture", lambda i: i == "architecture"),
        ("show me the architecture", lambda i: i == "architecture"),
        ("draw the architecture diagram", lambda i: i == "architecture"),
        ("how is auth structured?", lambda i: i != "architecture"),
    ]
    for query, ok in expectations:
        intent = (await intent_router(initial_state("psf/requests", query)))["intent"]
        check(f"intent: {query!r} → {intent}", ok(intent))

    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}{' — ' + detail if detail else ''}")
    passed = sum(ok for _, ok, _ in results)
    print(f"\n{passed}/{len(results)} checks passed")
    if "--dump" in sys.argv:
        print("DUMP " + json.dumps(dumps))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
