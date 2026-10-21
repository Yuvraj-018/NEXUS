from __future__ import annotations

import asyncio
import re
from typing import Any

from langchain_core.runnables import RunnableConfig

from agent.state import AgentState
from core.config import get_settings
from core.logging import get_logger
from indexing.embedder import embed_queries
from storage.chromadb_client import VectorStore

logger = get_logger("agent.retrieval")


_TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|spec|testing)/|(^|/)test_[^/]*$|_test\.\w+$|\.(test|spec)\.\w+$|(^|/)conftest\.py$"
)
# Tests mirror the code they exercise, so they embed close to almost any query and crowd out the
# implementation. Push them down unless the question is about tests.
_TEST_PENALTY = 0.08


async def semantic_search(store: VectorStore, repo: str, queries: list[str], top_k: int,
                          penalise_tests: bool = True) -> list[dict[str, Any]]:
    embeddings = await embed_queries(queries)
    results = await asyncio.gather(*(store.query(repo, e, top_k) for e in embeddings))
    best: dict[str, dict[str, Any]] = {}
    for rows in results:
        for row in rows:
            if penalise_tests and _TEST_PATH.search(row["file_path"]):
                row["distance"] += _TEST_PENALTY
            current = best.get(row["chunk_id"])
            if current is None or row["distance"] < current["distance"]:
                best[row["chunk_id"]] = row
    return sorted(best.values(), key=lambda r: r["distance"])


async def retrieval_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    store: VectorStore = config["configurable"]["vector_store"]
    repo = state["repo_full_name"]
    top_k = get_settings().retrieval_top_k
    seen = {c["chunk_id"] for c in state.get("retrieved_chunks", []) + state.get("traversed_chunks", [])}

    found: list[dict[str, Any]] = []
    # Exact metadata lookup for a named symbol beats embedding similarity; only on the first round,
    # follow-up rounds target reflection gaps and need semantic search.
    if state["intent"] == "direct_lookup" and state["iteration"] == 0 and state.get("target_symbol"):
        found = await store.get_by_symbol(repo, state["target_symbol"], limit=top_k)
        for row in found:
            row["distance"] = 0.0
    if not found:
        found = await semantic_search(store, repo, state["search_queries"] or [state["query"]], top_k,
                                      penalise_tests="test" not in state["query"].lower())
        found = found[: get_settings().retrieval_max_per_round]

    new = [c for c in found if c["chunk_id"] not in seen]
    logger.info("retrieval round", extra={"iteration": state["iteration"], "found": len(found), "new": len(new)})
    return {"retrieved_chunks": new, "frontier_ids": [c["chunk_id"] for c in new]}
