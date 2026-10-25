from __future__ import annotations

import json
import re
from typing import Any

from agent.state import AgentState
from core.llm import chat_json
from core.logging import get_logger

logger = get_logger("agent.intent_router")

INTENTS = {"direct_lookup", "multi_hop", "architectural", "architecture"}

# Unambiguous diagram requests skip the model entirely: no latency, no quota, no misclassification.
_ARCHITECTURE_COMMANDS = {"/architecture", "/arch"}
_ARCHITECTURE_PHRASES = re.compile(
    r"(show me the architecture|visuali[sz]e the (codebase|architecture)|draw the architecture"
    r"|architecture diagram|dependency graph)",
    re.IGNORECASE,
)


def is_architecture_request(query: str) -> bool:
    text = query.strip()
    return text.lower() in _ARCHITECTURE_COMMANDS or bool(_ARCHITECTURE_PHRASES.search(text))

SYSTEM_PROMPT = """You classify questions about a source code repository and plan code searches.

Intents:
- direct_lookup: asks about one specific, named symbol (function, class, method).
- multi_hop: asks how a behaviour or flow works end to end; answering requires following calls across functions.
- architectural: asks in words how a subsystem or concern is structured; answering requires surveying many files.
- architecture: asks for a diagram or visualization of the whole codebase's module structure.

Respond with a JSON object:
{"intent": "<direct_lookup|multi_hop|architectural|architecture>",
 "target_symbol": "<bare identifier for direct_lookup, else empty string>",
 "search_queries": ["2-4 short search queries phrased like code or docstrings that would retrieve the relevant code"]}
Search queries must be specific to this question (reuse identifiers it mentions); never generic phrases like "error handling".

Examples:
Q: What does `authenticate_user` do?
{"intent": "direct_lookup", "target_symbol": "authenticate_user", "search_queries": ["authenticate_user function", "verify user credentials"]}

Q: Explain the Router.add_api_route method
{"intent": "direct_lookup", "target_symbol": "add_api_route", "search_queries": ["add_api_route router method", "register API route"]}

Q: Walk me through what happens when a user resets their password
{"intent": "multi_hop", "target_symbol": "", "search_queries": ["password reset request handler", "generate password reset token", "send reset email", "update user password hash"]}

Q: What happens after a webhook event is received?
{"intent": "multi_hop", "target_symbol": "", "search_queries": ["webhook endpoint handler", "verify webhook signature", "dispatch event to handler"]}

Q: How is authentication structured in this codebase?
{"intent": "architectural", "target_symbol": "", "search_queries": ["authentication middleware", "login session token", "user permissions check", "auth configuration"]}

Q: How is the data access layer organised?
{"intent": "architectural", "target_symbol": "", "search_queries": ["database session connection", "repository model query", "ORM model definition"]}

Q: How is the codebase structured? Draw it for me.
{"intent": "architecture", "target_symbol": "", "search_queries": []}

Q: Can you visualize how the modules depend on each other?
{"intent": "architecture", "target_symbol": "", "search_queries": []}"""


def _clean_symbol(raw: Any) -> str:
    symbol = str(raw or "").strip().strip("`").removesuffix("()")
    return symbol.rsplit(".", 1)[-1]


async def intent_router(state: AgentState) -> dict[str, Any]:
    if is_architecture_request(state["query"]):
        logger.info("intent classified", extra={"intent": "architecture", "via": "command"})
        return {"intent": "architecture", "target_symbol": "", "search_queries": [state["query"]]}
    result = await chat_json([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Q: {state['query']}"},
    ], fast=True)
    intent = result.get("intent") if result.get("intent") in INTENTS else "multi_hop"
    queries = [q for q in result.get("search_queries", []) if isinstance(q, str) and q.strip()][:4]
    symbol = _clean_symbol(result.get("target_symbol")) if intent == "direct_lookup" else ""
    if intent == "direct_lookup" and not symbol:
        intent = "multi_hop"
    logger.info("intent classified", extra={"intent": intent, "target_symbol": symbol, "queries": json.dumps(queries)})
    return {
        "intent": intent,
        "target_symbol": symbol,
        "search_queries": [state["query"], *queries],
    }
