from __future__ import annotations

from collections.abc import AsyncIterator
from functools import lru_cache
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from agent.nodes.architecture import architecture_node
from agent.nodes.graph_traversal import graph_traversal_node
from agent.nodes.intent_router import intent_router
from agent.nodes.reflection import reflection_node
from agent.nodes.retrieval import retrieval_node
from agent.nodes.synthesizer import synthesizer_node
from agent.state import AgentState
from core.config import get_settings
from core.exceptions import RepoNotIndexedError
from storage.chromadb_client import VectorStore


def _after_intent(state: AgentState) -> str:
    # Diagram requests are answered from the code graph alone: no retrieval, reflection or LLM synthesis.
    return "architecture" if state["intent"] == "architecture" else "retrieval"


def _after_retrieval(state: AgentState) -> str:
    return "graph_traversal" if state["intent"] == "multi_hop" else "reflection"


def _after_reflection(state: AgentState) -> str:
    return "retrieval" if state["needs_more"] else "synthesizer"


@lru_cache
def build_agent() -> CompiledStateGraph:
    graph = StateGraph(AgentState)
    graph.add_node("intent_router", intent_router)
    graph.add_node("retrieval", retrieval_node)
    graph.add_node("graph_traversal", graph_traversal_node)
    graph.add_node("reflection", reflection_node)
    graph.add_node("synthesizer", synthesizer_node)
    graph.add_node("architecture", architecture_node)

    graph.add_edge(START, "intent_router")
    graph.add_conditional_edges("intent_router", _after_intent, {
        "architecture": "architecture", "retrieval": "retrieval",
    })
    graph.add_conditional_edges("retrieval", _after_retrieval, {
        "graph_traversal": "graph_traversal", "reflection": "reflection",
    })
    graph.add_edge("graph_traversal", "reflection")
    graph.add_conditional_edges("reflection", _after_reflection, {
        "retrieval": "retrieval", "synthesizer": "synthesizer",
    })
    graph.add_edge("synthesizer", END)
    graph.add_edge("architecture", END)
    return graph.compile()


def initial_state(repo_full_name: str, query: str) -> AgentState:
    return AgentState(
        query=query,
        repo_full_name=repo_full_name,
        intent="",
        target_symbol="",
        search_queries=[],
        retrieved_chunks=[],
        traversed_chunks=[],
        frontier_ids=[],
        reflection="",
        needs_more=False,
        iteration=0,
        max_iterations=get_settings().agent_max_iterations,
        final_answer="",
        citations=[],
        visualization=None,
    )


def _stage_event(node: str, update: dict[str, Any]) -> dict[str, Any]:
    """Compact, UI-facing summary of what a node just did."""
    if node == "intent_router":
        return {"stage": "intent", "intent": update.get("intent"), "target_symbol": update.get("target_symbol"),
                "queries": update.get("search_queries", [])[1:]}
    if node == "retrieval":
        return {"stage": "retrieval", "new_chunks": len(update.get("retrieved_chunks", []))}
    if node == "graph_traversal":
        return {"stage": "traversal", "added": len(update.get("traversed_chunks", []))}
    if node == "architecture":
        return {"stage": "architecture"}
    if node == "reflection":
        return {"stage": "reflection", "needs_more": bool(update.get("needs_more")),
                "note": str(update.get("reflection", ""))[:300]}
    return {"stage": "synthesis"}


async def stream_query(store: VectorStore, repo_full_name: str, query: str) -> AsyncIterator[dict[str, Any]]:
    """Yields {"event": "status"|"token"|"done", "data": {...}} while the agent runs."""
    if not await store.collection_exists(repo_full_name):
        raise RepoNotIndexedError(f"{repo_full_name} is not indexed yet")
    summary: dict[str, Any] = {"intent": "", "iterations": 0, "chunks_considered": 0,
                               "final_answer": "", "citations": [], "visualization": None}
    async for mode, chunk in build_agent().astream(
        initial_state(repo_full_name, query),
        config={"configurable": {"vector_store": store}, "recursion_limit": 50},
        stream_mode=["updates", "custom"],
    ):
        if mode == "custom":
            yield {"event": "token", "data": {"text": chunk["token"]}}
            continue
        for node, update in chunk.items():
            update = update or {}
            summary["intent"] = update.get("intent", summary["intent"])
            summary["iterations"] = update.get("iteration", summary["iterations"])
            summary["chunks_considered"] += len(update.get("retrieved_chunks", [])) + len(update.get("traversed_chunks", []))
            if node in ("synthesizer", "architecture"):
                summary["final_answer"], summary["citations"] = update["final_answer"], update["citations"]
                summary["visualization"] = update.get("visualization")
            yield {"event": "status", "data": _stage_event(node, update)}
    yield {"event": "done", "data": summary}


async def run_query(store: VectorStore, repo_full_name: str, query: str) -> dict[str, Any]:
    if not await store.collection_exists(repo_full_name):
        raise RepoNotIndexedError(f"{repo_full_name} is not indexed yet")
    final = await build_agent().ainvoke(
        initial_state(repo_full_name, query),
        config={"configurable": {"vector_store": store}, "recursion_limit": 50},
    )
    return {
        "final_answer": final["final_answer"],
        "citations": final["citations"],
        "intent": final["intent"],
        "iterations": final["iteration"],
        "chunks_considered": len(final["retrieved_chunks"]) + len(final["traversed_chunks"]),
        "visualization": final.get("visualization"),
    }
