from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import httpx
import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from agent.graph import run_query
from core.config import get_settings
from core.exceptions import (
    CodeAgentError, ConfigurationError, DatabaseError, GitHubAPIError, GitHubAuthError, LLMError,
    RepoNotFoundError, RepoNotIndexedError, VectorStoreError,
)
from core.logging import get_logger, setup_logging
from github_app.auth import get_repo_installation_id
from github_app.client import GitHubClient
from github_app.webhooks import router as webhook_router
from storage.chromadb_client import VectorStore
from storage.graph_db import GraphDB
from storage.postgres_client import PostgresClient
from tasks.celery_app import index_repo_task

settings = get_settings()
setup_logging(settings.log_level)
logger = get_logger("api")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    db = PostgresClient(settings.asyncpg_dsn)
    await db.connect()
    app.state.db = db
    app.state.vector_store = None
    failed = await db.fail_stale_jobs(settings.stale_job_minutes)
    if failed:
        logger.warning("stale indexing jobs marked failed on startup", extra={"job_ids": failed})
    yield
    await db.close()


app = FastAPI(title="Codebase Intelligence Agent", version="0.1.0", lifespan=lifespan)
app.include_router(webhook_router)

_STATUS_FOR: list[tuple[type[CodeAgentError], int]] = [
    (RepoNotFoundError, 404),
    (RepoNotIndexedError, 409),
    (GitHubAuthError, 502),
    (GitHubAPIError, 502),
    (LLMError, 503),
    (VectorStoreError, 503),
    (DatabaseError, 503),
    (ConfigurationError, 500),
]


@app.exception_handler(CodeAgentError)
async def domain_error_handler(_: Request, exc: CodeAgentError) -> JSONResponse:
    status = next((code for cls, code in _STATUS_FOR if isinstance(exc, cls)), 500)
    if status >= 500:
        logger.error("request failed", extra={"error_type": type(exc).__name__, "error": str(exc)})
    return JSONResponse(status_code=status, content={"detail": str(exc), "error": type(exc).__name__})


async def vector_store(request: Request) -> VectorStore:
    # Created lazily on the API's event loop so a ChromaDB outage at boot does not block startup.
    if request.app.state.vector_store is None:
        request.app.state.vector_store = await VectorStore.connect()
    return request.app.state.vector_store


class IndexRequest(BaseModel):
    repo_full_name: str = Field(pattern=r"^[\w.-]+/[\w.-]+$")
    installation_id: int | None = None


class QueryRequest(BaseModel):
    repo_full_name: str
    query: str = Field(min_length=3, max_length=2000)


class Citation(BaseModel):
    file_path: str
    start_line: int
    end_line: int
    name: str
    snippet: str


class QueryResponse(BaseModel):
    final_answer: str
    citations: list[Citation]
    intent: str
    iterations: int
    chunks_considered: int
    latency_ms: int


@app.post("/api/repos/index", status_code=202)
async def trigger_indexing(body: IndexRequest, request: Request) -> dict[str, Any]:
    db: PostgresClient = request.app.state.db
    repo = await db.get_repo_by_full_name(body.repo_full_name)
    if repo is None:
        installation_id = body.installation_id
        if installation_id is None and settings.github_app_id:
            installation_id = await get_repo_installation_id(body.repo_full_name)
        def fetch_meta(g: Any) -> tuple[int, str, str]:
            gh_repo = g.get_repo(body.repo_full_name)
            return gh_repo.id, gh_repo.full_name, gh_repo.default_branch

        try:
            github_id, full_name, default_branch = await GitHubClient(installation_id).run(fetch_meta)
        except GitHubAPIError as exc:
            raise HTTPException(status_code=404, detail=f"GitHub repo {body.repo_full_name} not accessible") from exc
        repo = await db.upsert_repo(github_id, full_name, installation_id, default_branch)
    job_id = await db.create_job(str(repo["id"]), "manual")
    await asyncio.to_thread(index_repo_task.delay, str(repo["id"]), job_id)
    return {"repo_id": str(repo["id"]), "job_id": job_id, "status": "queued"}


@app.get("/api/repos")
async def list_repos(request: Request) -> list[dict[str, Any]]:
    return await request.app.state.db.list_repos()


@app.get("/api/repos/{repo_id}/status")
async def repo_status(repo_id: UUID, request: Request) -> dict[str, Any]:
    db: PostgresClient = request.app.state.db
    repo = await db.get_repo(str(repo_id))
    graph: dict[str, int] | None = None
    try:
        async with GraphDB.open(repo["full_name"]) as g:
            graph = await g.counts()
    except RepoNotIndexedError:
        graph = None
    return {
        "repo": repo,
        "graph": graph,
        "last_indexed_commit": await db.latest_indexed_commit(str(repo_id)),
        "jobs": await db.list_jobs(str(repo_id)),
    }


@app.post("/api/query", response_model=QueryResponse)
async def query(body: QueryRequest, request: Request) -> QueryResponse:
    db: PostgresClient = request.app.state.db
    repo = await db.get_repo_by_full_name(body.repo_full_name)
    if repo is None:
        raise RepoNotFoundError(f"{body.repo_full_name} is not registered")
    if repo["indexed_at"] is None:
        raise RepoNotIndexedError("Repository not indexed yet")
    started = time.perf_counter()
    result = await run_query(await vector_store(request), repo["full_name"], body.query)
    latency_ms = int((time.perf_counter() - started) * 1000)
    await db.record_query(str(repo["id"]), body.query, result["final_answer"], result["citations"], latency_ms)
    return QueryResponse(**result, latency_ms=latency_ms)


async def _check(name: str, probe: Awaitable[Any]) -> tuple[str, dict[str, Any]]:
    try:
        detail = await asyncio.wait_for(probe, timeout=5.0)
        return name, {"status": "ok", **(detail or {})}
    except (CodeAgentError, RedisError, httpx.HTTPError, OSError, asyncio.TimeoutError) as exc:
        return name, {"status": "error", "error": f"{type(exc).__name__}: {exc}"}


async def _redis_probe() -> None:
    client = aioredis.from_url(settings.redis_url)
    try:
        await client.ping()
    finally:
        await client.aclose()


async def _chroma_probe(request: Request) -> None:
    await (await vector_store(request)).heartbeat()


async def _ollama_probe() -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=5.0) as client:
        response = await client.get(f"{settings.ollama_url}/api/tags")
        response.raise_for_status()
    models = [m["name"] for m in response.json().get("models", [])]
    if not any(m.split(":")[0] == settings.embedding_model.split(":")[0] for m in models):
        raise ConfigurationError(f"embedding model {settings.embedding_model} not pulled")
    return {"models": models}


@app.get("/api/health")
async def health(request: Request) -> JSONResponse:
    results = dict(await asyncio.gather(
        _check("postgres", request.app.state.db.ping()),
        _check("redis", _redis_probe()),
        _check("chromadb", _chroma_probe(request)),
        _check("ollama", _ollama_probe()),
    ))
    healthy = all(r["status"] == "ok" for r in results.values())
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={"status": "ok" if healthy else "degraded", "services": results},
    )
