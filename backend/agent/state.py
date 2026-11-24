from __future__ import annotations

import operator
from typing import Annotated, TypedDict


class AgentState(TypedDict):
    # Input
    query: str
    repo_full_name: str

    # Classification
    intent: str  # "direct_lookup" | "multi_hop" | "architectural"
    target_symbol: str  # symbol named in a direct_lookup query, "" otherwise

    # Retrieval
    search_queries: list[str]
    retrieved_chunks: Annotated[list[dict], operator.add]
    traversed_chunks: Annotated[list[dict], operator.add]
    frontier_ids: list[str]  # chunk ids added by the latest retrieval round; graph traversal expands these

    # Reasoning
    reflection: str
    needs_more: bool
    iteration: int
    max_iterations: int

    # Output
    final_answer: str
    citations: list[dict]
    visualization: dict | None  # set only by the architecture node: {"type": "architecture_graph", "data": ...}


def all_chunks(state: AgentState) -> list[dict]:
    """Retrieved and traversed chunks in one relevance order, de-duplicated by chunk id.

    Traversed neighbours carry the distance of the chunk that led to them (plus a hop penalty), so a
    callee of the best hit outranks a weak semantic match instead of being cut off by the budget.
    """
    seen: dict[str, dict] = {}
    for chunk in state.get("retrieved_chunks", []) + state.get("traversed_chunks", []):
        seen.setdefault(chunk["chunk_id"], chunk)
    return sorted(seen.values(), key=lambda c: c.get("distance", 1.0))


def chunk_index(chunks: list[dict], limit: int) -> str:
    """One line per chunk, so a prompt can see everything gathered even when code bodies don't fit."""
    lines = []
    for c in chunks[:limit]:
        owner = f"{c['parent_class']}." if c.get("parent_class") else ""
        lines.append(f"- [{c['file_path']}:{c['start_line']}-{c['end_line']}] {c['node_type']} {owner}{c['name']}")
    if len(chunks) > limit:
        lines.append(f"- ... and {len(chunks) - limit} lower-ranked chunks")
    return "\n".join(lines)


def format_context(chunks: list[dict], char_budget: int) -> str:
    blocks: list[str] = []
    used = 0
    for c in chunks:
        owner = f" (class {c['parent_class']})" if c.get("parent_class") else ""
        relation = f" — {c['relation']} of retrieved code" if c.get("relation") else ""
        header = f"### [{c['file_path']}:{c['start_line']}-{c['end_line']}] {c['node_type']} {c['name']}{owner}{relation}"
        block = f"{header}\n```{c.get('language', '')}\n{c['content']}\n```"
        if used + len(block) > char_budget:
            remaining = char_budget - used - len(header) - 20
            if remaining < 400:
                break
            block = f"{header}\n```{c.get('language', '')}\n{c['content'][:remaining]}\n... [truncated]\n```"
        blocks.append(block)
        used += len(block)
    return "\n\n".join(blocks)
