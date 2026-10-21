from __future__ import annotations

from typing import Any

from agent.state import AgentState, all_chunks, chunk_index, format_context
from core.config import get_settings
from core.llm import chat_json
from core.logging import get_logger

logger = get_logger("agent.reflection")

_INDEX_LIMIT = 30
# A follow-up round that surfaces fewer new chunks than this is converging; stop looping.
_MIN_NEW_CHUNKS = 3

SYSTEM_PROMPT = """You decide whether the code gathered so far is enough to answer a question about a codebase.
You get an index of every gathered code unit plus the full code of the most relevant ones.
A gap is a specific function, step or component that the answer depends on and that appears in neither.
Set "sufficient" to true unless a missing piece would make the answer wrong or leave its core unexplained.
Never report as a gap something that appears in the index.
Respond with a JSON object:
{"sufficient": true|false,
 "gaps": ["specific missing piece", ...],
 "follow_up_queries": ["short code-search query targeting each gap", ...]}"""


async def reflection_node(state: AgentState) -> dict[str, Any]:
    iteration = state["iteration"]
    if iteration >= state["max_iterations"]:
        return {"needs_more": False, "reflection": "iteration budget exhausted"}
    if iteration > 0 and len(state.get("frontier_ids", [])) < _MIN_NEW_CHUNKS:
        # The previous follow-up round found (almost) nothing new; another round would repeat it.
        return {"needs_more": False, "reflection": "follow-up retrieval found little new code"}

    chunks = all_chunks(state)
    context = format_context(chunks, get_settings().reflection_context_char_budget)
    result = await chat_json([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Question: {state['query']}\n\n"
                                    f"Index of gathered code:\n{chunk_index(chunks, _INDEX_LIMIT) or '(none)'}\n\n"
                                    f"Most relevant code:\n{context or '(none)'}\n\n"
                                    "What essential parts of this question are NOT covered by the gathered code?"},
    ], fast=True)
    gaps = [g for g in result.get("gaps", []) if isinstance(g, str) and g.strip()]
    follow_ups = [q for q in result.get("follow_up_queries", []) if isinstance(q, str) and q.strip()][:4]
    needs_more = not bool(result.get("sufficient")) and bool(gaps or follow_ups)
    logger.info("reflection", extra={"iteration": iteration, "needs_more": needs_more, "gaps": len(gaps)})

    if not needs_more:
        return {"needs_more": False, "reflection": "; ".join(gaps) or "sufficient"}
    return {
        "needs_more": True,
        "reflection": "; ".join(gaps),
        "iteration": iteration + 1,
        "search_queries": follow_ups or gaps[:4],
    }
