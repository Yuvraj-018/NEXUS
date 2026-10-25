from __future__ import annotations

import re
from typing import Any

from langgraph.config import get_stream_writer

from agent.state import AgentState, all_chunks, format_context
from core.config import get_settings
from core.llm import chat_stream
from core.logging import get_logger

logger = get_logger("agent.synthesizer")

CITATION = re.compile(r"\[`?([^\[\]\s`]+?):(\d+)\s*[-–—]\s*(\d+)`?\]")
# Models sometimes ignore the bracket format and quote a location as a code span instead
# (`src/app/x.py:10-20`). Only spans shaped like a file path with a line range are converted, and every
# converted citation is still validated against the retrieved chunks.
BACKTICK_CITATION = re.compile(r"(?<!\[)`([^`\s\[\]]+\.\w+):(\d+)\s*[-–—]\s*(\d+)`(?!\])")
_SNIPPET_LINES = 15

SYSTEM_PROMPT = """You are a senior engineer explaining a codebase using ONLY the code excerpts provided.

Rules:
- Answer in clear prose paragraphs. Use lists only for enumerations, never for the explanation itself.
- Every claim about how the code works must be followed by a citation exactly in the form
  [file_path:start_line-end_line], copied from the excerpt headers.
- When you show code, copy it verbatim from the excerpts in a fenced block.
- If the excerpts do not show something, say so plainly instead of guessing.
- End with a section titled "## Code Locations" listing every cited location as
  `- [file_path:start_line-end_line] — symbol name: one-line role`."""


def extract_citations(answer: str, chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only citations that point inside a chunk the model was actually shown."""
    by_file: dict[str, list[dict[str, Any]]] = {}
    for c in chunks:
        by_file.setdefault(c["file_path"], []).append(c)
    citations: dict[tuple[str, int, int], dict[str, Any]] = {}
    def overlap(c: dict[str, Any], start: int, end: int) -> float:
        inter = min(end, c["end_line"]) - max(start, c["start_line"]) + 1
        union = max(end, c["end_line"]) - min(start, c["start_line"]) + 1
        return inter / union if inter > 0 else 0.0

    for path, start_s, end_s in CITATION.findall(answer):
        start, end = int(start_s), int(end_s)
        # Best line-range overlap, so a citation of a whole class maps to the class, not its first method.
        candidates = [(overlap(c, start, end), c) for c in by_file.get(path, [])]
        score, match = max(candidates, key=lambda pair: pair[0], default=(0.0, None))
        if score == 0.0:
            match = None
        if match is None or (path, start, end) in citations:
            continue
        citations[(path, start, end)] = {
            "file_path": path,
            "start_line": start,
            "end_line": end,
            "name": match["name"],
            "snippet": "\n".join(match["content"].splitlines()[:_SNIPPET_LINES]),
        }
    return list(citations.values())


async def synthesizer_node(state: AgentState) -> dict[str, Any]:
    chunks = all_chunks(state)
    if not chunks:
        return {
            "final_answer": "I could not find any code in the indexed repository related to this question.",
            "citations": [],
        }
    context = format_context(chunks, get_settings().llm_context_char_budget)
    # Tokens go to the custom stream as they arrive (a no-op unless the caller streams "custom" mode).
    writer = get_stream_writer()
    parts: list[str] = []
    async for delta in chat_stream(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Question: {state['query']}\n\nCode excerpts:\n\n{context}"},
        ],
        temperature=0.2,
        max_tokens=2500,
    ):
        parts.append(delta)
        writer({"token": delta})
    answer = "".join(parts)
    answer = BACKTICK_CITATION.sub(lambda m: f"[{m.group(1)}:{m.group(2)}-{m.group(3)}]", answer)
    answer = CITATION.sub(lambda m: f"[{m.group(1)}:{m.group(2)}-{m.group(3)}]", answer)
    citations = extract_citations(answer, chunks)
    logger.info("answer synthesised", extra={"chunks": len(chunks), "citations": len(citations)})
    return {"final_answer": answer, "citations": citations}
