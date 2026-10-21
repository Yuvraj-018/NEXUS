from __future__ import annotations

import asyncio

import httpx

from core.config import get_settings
from core.exceptions import EmbeddingError
from core.logging import get_logger
from indexing.chunker import CodeChunk

logger = get_logger("indexing.embedder")

# nomic-embed-text is trained with task prefixes; documents and queries must use the matching one
# or retrieval quality drops noticeably.
_DOC_PREFIX = "search_document: "
_QUERY_PREFIX = "search_query: "
_MIN_EMBED_CHARS = 500


def embedding_text(chunk: CodeChunk) -> str:
    owner = f" in class {chunk.parent_class}" if chunk.parent_class else ""
    parts = [
        f"Code in {chunk.language}, file: {chunk.file_path}",
        f"Type: {chunk.node_type} named {chunk.name}{owner}",
    ]
    if chunk.docstring:
        parts.append(chunk.docstring)
    parts.append(chunk.content)
    return "\n".join(parts)


async def _embed_one(client: httpx.AsyncClient, text: str) -> list[float]:
    settings = get_settings()
    text = text[: settings.embedding_max_chars]
    last_error: Exception | None = None
    attempt = 0
    while attempt < settings.embedding_max_retries:
        try:
            response = await client.post(
                f"{settings.ollama_url}/api/embed", json={"model": settings.embedding_model, "input": text}
            )
        except httpx.HTTPError as exc:
            # httpx timeouts stringify to ""; keep the type so the stored job error is readable.
            last_error = EmbeddingError(f"{type(exc).__name__}: {exc}")
        else:
            if response.status_code == 200:
                try:
                    return response.json()["embeddings"][0]
                except (KeyError, IndexError, ValueError) as exc:
                    raise EmbeddingError(f"malformed Ollama embedding response: {exc}") from exc
            if response.status_code == 400 and "context length" in response.text and len(text) > _MIN_EMBED_CHARS:
                # Dense code can exceed the token budget even under the char cap; shrink and retry.
                text = text[: int(len(text) * 0.75)]
                continue
            if response.status_code < 500:
                raise EmbeddingError(f"Ollama rejected embedding request ({response.status_code}): {response.text[:300]}")
            last_error = EmbeddingError(f"Ollama returned {response.status_code}: {response.text[:300]}")
        attempt += 1
        if attempt < settings.embedding_max_retries:
            delay = 2 ** (attempt - 1)
            logger.warning(
                "embedding request failed, retrying",
                extra={"attempt": attempt, "delay_s": delay, "error": str(last_error)},
            )
            await asyncio.sleep(delay)
    raise EmbeddingError(f"Ollama embedding failed after {settings.embedding_max_retries} attempts: {last_error}")


async def embed_texts(texts: list[str]) -> list[list[float]]:
    settings = get_settings()
    vectors: list[list[float]] = []
    async with httpx.AsyncClient(timeout=settings.embedding_timeout_seconds) as client:
        for start in range(0, len(texts), settings.embedding_batch_size):
            batch = texts[start:start + settings.embedding_batch_size]
            vectors.extend(await asyncio.gather(*(_embed_one(client, t) for t in batch)))
    return vectors


async def embed_chunks(chunks: list[CodeChunk]) -> list[list[float]]:
    return await embed_texts([_DOC_PREFIX + embedding_text(c) for c in chunks])


async def embed_queries(queries: list[str]) -> list[list[float]]:
    return await embed_texts([_QUERY_PREFIX + q for q in queries])
