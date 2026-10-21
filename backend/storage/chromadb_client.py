from __future__ import annotations

import hashlib
import re
from typing import Any

import chromadb
import httpx
from chromadb.api.async_api import AsyncClientAPI
from chromadb.api.models.AsyncCollection import AsyncCollection
from chromadb.errors import ChromaError, NotFoundError

from core.config import get_settings
from core.exceptions import RepoNotIndexedError, VectorStoreError
from core.logging import get_logger
from indexing.chunker import CodeChunk

logger = get_logger("storage.chromadb")

_WRITE_BATCH = 500
_READ_PAGE = 2000
_MAX_COLLECTION_NAME = 63
_VECTOR_ERRORS = (ChromaError, httpx.HTTPError, ValueError)


def collection_name(repo_full_name: str) -> str:
    name = "repo_" + re.sub(r"[^a-z0-9]", "_", repo_full_name.lower())
    if len(name) > _MAX_COLLECTION_NAME:
        digest = hashlib.sha1(repo_full_name.encode()).hexdigest()[:8]
        name = f"{name[:_MAX_COLLECTION_NAME - 9]}_{digest}"
    return name


def chunk_metadata(chunk: CodeChunk, content_hash: str) -> dict[str, Any]:
    return {
        "repo_full_name": chunk.repo_full_name,
        "file_path": chunk.file_path,
        "language": chunk.language,
        "node_type": chunk.node_type,
        "name": chunk.name,
        "symbol": chunk.symbol,
        "start_line": chunk.start_line,
        "end_line": chunk.end_line,
        "parent_class": chunk.parent_class or "",
        "docstring": chunk.docstring or "",
        "content_hash": content_hash,
    }


def _rows(ids: list[str], documents: list[str] | None, metadatas: list[Any] | None,
          distances: list[float] | None = None) -> list[dict[str, Any]]:
    rows = []
    for i, chunk_id in enumerate(ids):
        row: dict[str, Any] = {"chunk_id": chunk_id, **dict((metadatas or [{}] * len(ids))[i] or {})}
        row["content"] = documents[i] if documents else ""
        if distances is not None:
            row["distance"] = distances[i]
        rows.append(row)
    return rows


class VectorStore:
    def __init__(self, client: AsyncClientAPI) -> None:
        self._client = client

    @classmethod
    async def connect(cls) -> VectorStore:
        s = get_settings()
        try:
            client = await chromadb.AsyncHttpClient(host=s.chromadb_host, port=s.chromadb_port, ssl=s.chromadb_ssl)
        except _VECTOR_ERRORS as exc:
            raise VectorStoreError(f"cannot connect to ChromaDB at {s.chromadb_url}: {exc}") from exc
        return cls(client)

    async def heartbeat(self) -> None:
        try:
            await self._client.heartbeat()
        except _VECTOR_ERRORS as exc:
            raise VectorStoreError(f"ChromaDB heartbeat failed: {exc}") from exc

    async def _collection(self, repo_full_name: str, create: bool = False) -> AsyncCollection:
        name = collection_name(repo_full_name)
        try:
            if create:
                return await self._client.get_or_create_collection(
                    name, configuration={"hnsw": {"space": "cosine"}}, embedding_function=None,
                )
            return await self._client.get_collection(name, embedding_function=None)
        except NotFoundError as exc:
            raise RepoNotIndexedError(f"no vector collection for {repo_full_name}") from exc
        except _VECTOR_ERRORS as exc:
            raise VectorStoreError(f"collection access failed for {repo_full_name}: {exc}") from exc

    async def delete_collection(self, repo_full_name: str) -> None:
        try:
            await self._client.delete_collection(collection_name(repo_full_name))
        except NotFoundError:
            return
        except _VECTOR_ERRORS as exc:
            raise VectorStoreError(f"deleting collection for {repo_full_name} failed: {exc}") from exc

    async def collection_exists(self, repo_full_name: str) -> bool:
        try:
            await self._collection(repo_full_name)
            return True
        except RepoNotIndexedError:
            return False

    async def existing_hashes(self, repo_full_name: str) -> dict[str, str]:
        """chunk_id -> content_hash of everything currently stored, used to skip re-embedding unchanged chunks."""
        collection = await self._collection(repo_full_name, create=True)
        hashes: dict[str, str] = {}
        offset = 0
        try:
            while True:
                page = await collection.get(include=["metadatas"], limit=_READ_PAGE, offset=offset)
                for chunk_id, meta in zip(page["ids"], page["metadatas"] or []):
                    hashes[chunk_id] = str((meta or {}).get("content_hash", ""))
                if len(page["ids"]) < _READ_PAGE:
                    return hashes
                offset += _READ_PAGE
        except _VECTOR_ERRORS as exc:
            raise VectorStoreError(f"listing chunks failed for {repo_full_name}: {exc}") from exc

    async def upsert_chunks(
        self, repo_full_name: str, chunks: list[CodeChunk], embeddings: list[list[float]], hashes: list[str]
    ) -> None:
        collection = await self._collection(repo_full_name, create=True)
        try:
            for start in range(0, len(chunks), _WRITE_BATCH):
                batch = chunks[start:start + _WRITE_BATCH]
                await collection.upsert(
                    ids=[c.chunk_id for c in batch],
                    embeddings=embeddings[start:start + _WRITE_BATCH],
                    documents=[c.content for c in batch],
                    metadatas=[chunk_metadata(c, h) for c, h in zip(batch, hashes[start:start + _WRITE_BATCH])],
                )
        except _VECTOR_ERRORS as exc:
            raise VectorStoreError(f"upsert failed for {repo_full_name}: {exc}") from exc

    async def delete_ids(self, repo_full_name: str, ids: list[str]) -> None:
        if not ids:
            return
        collection = await self._collection(repo_full_name, create=True)
        try:
            for start in range(0, len(ids), _WRITE_BATCH):
                await collection.delete(ids=ids[start:start + _WRITE_BATCH])
        except _VECTOR_ERRORS as exc:
            raise VectorStoreError(f"delete failed for {repo_full_name}: {exc}") from exc

    async def query(
        self, repo_full_name: str, embedding: list[float], top_k: int, where: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        collection = await self._collection(repo_full_name)
        scope: dict[str, Any] = {"repo_full_name": repo_full_name}
        try:
            result = await collection.query(
                query_embeddings=[embedding],
                n_results=top_k,
                where={"$and": [scope, where]} if where else scope,
                include=["documents", "metadatas", "distances"],
            )
        except _VECTOR_ERRORS as exc:
            raise VectorStoreError(f"similarity search failed for {repo_full_name}: {exc}") from exc
        return _rows(
            result["ids"][0],
            (result["documents"] or [[]])[0],
            (result["metadatas"] or [[]])[0],
            (result["distances"] or [[]])[0],
        )

    async def get_by_ids(self, repo_full_name: str, ids: list[str]) -> list[dict[str, Any]]:
        if not ids:
            return []
        collection = await self._collection(repo_full_name)
        try:
            result = await collection.get(ids=ids, include=["documents", "metadatas"])
        except _VECTOR_ERRORS as exc:
            raise VectorStoreError(f"get by id failed for {repo_full_name}: {exc}") from exc
        return _rows(result["ids"], result["documents"], result["metadatas"])

    async def get_by_symbol(self, repo_full_name: str, symbol: str, limit: int) -> list[dict[str, Any]]:
        collection = await self._collection(repo_full_name)
        try:
            result = await collection.get(
                where={"$and": [{"repo_full_name": repo_full_name}, {"symbol": {"$eq": symbol}}]},
                include=["documents", "metadatas"],
                limit=limit,
            )
        except _VECTOR_ERRORS as exc:
            raise VectorStoreError(f"symbol lookup failed for {repo_full_name}: {exc}") from exc
        return _rows(result["ids"], result["documents"], result["metadatas"])
