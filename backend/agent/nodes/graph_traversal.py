from __future__ import annotations

from typing import Any

from langchain_core.runnables import RunnableConfig

from agent.state import AgentState
from core.config import get_settings
from core.exceptions import RepoNotIndexedError
from core.logging import get_logger
from storage.chromadb_client import VectorStore
from storage.graph_db import GraphDB

logger = get_logger("agent.graph_traversal")

# A neighbour ranks just behind the retrieved chunk that led to it. Callees rank above callers:
# they explain what the code does, callers only how it is reached.
_HOP_PENALTY = {"callee": 0.05, "caller": 0.10}


async def graph_traversal_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Expand the latest retrieval round one hop along call edges: what it calls, and who calls it."""
    store: VectorStore = config["configurable"]["vector_store"]
    repo = state["repo_full_name"]
    frontier = state.get("frontier_ids", [])
    if not frontier:
        return {}

    try:
        async with GraphDB.open(repo) as graph:
            edges = await graph.neighbours(frontier)
    except RepoNotIndexedError:
        logger.warning("code graph missing; skipping traversal")
        return {}

    origin_distance = {c["chunk_id"]: c.get("distance", 1.0) for c in state.get("retrieved_chunks", [])}
    seen = {c["chunk_id"] for c in state.get("retrieved_chunks", []) + state.get("traversed_chunks", [])}
    best: dict[str, tuple[float, str]] = {}
    for origin, neighbour, relation in edges:
        if neighbour in seen:
            continue
        score = origin_distance.get(origin, 1.0) + _HOP_PENALTY[relation]
        if neighbour not in best or score < best[neighbour][0]:
            best[neighbour] = (score, relation)
    ranked = sorted(best, key=lambda i: best[i][0])[: get_settings().traversal_max_neighbors]

    chunks = await store.get_by_ids(repo, ranked)
    for chunk in chunks:
        chunk["distance"], chunk["relation"] = best[chunk["chunk_id"]]
    logger.info("graph traversal", extra={"frontier": len(frontier), "edges": len(edges), "added": len(chunks)})
    return {"traversed_chunks": chunks}
