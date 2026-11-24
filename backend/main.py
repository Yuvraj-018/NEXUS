from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import redis.asyncio as aioredis
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from agent.graph import run_query, stream_query
from auth.dependencies import get_current_user, require_repo_access
from auth.permissions import accessible_repo_names
from auth.routes import router as auth_router
from auth.session import SessionData, get_redis
from core.config import get_settings
from core.exceptions import (
    AuthError, CodeAgentError, ConfigurationError, DatabaseError, GitHubAPIError, GitHubAuthError, LLMError,
    RepoNotFoundError, RepoNotIndexedError, VectorStoreError,
)
from core.logging import get_logger, setup_logging
from github_app.auth import get_repo_installation_id
from github_app.client import GitHubClient
from github_app.user_repos import invalidate_user_repos
from github_app.user_repos import router as github_repos_router
from github_app.webhooks import router as webhook_router
from indexing.ast_parser import spec_for_path
from indexing.cloner import checkout_dir
from ratelimit.middleware import rate_limit_query
from ratelimit.token_bucket import TokenBucket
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
    app.state.token_bucket = TokenBucket(
        get_redis(), max_tokens=settings.rate_limit_capacity, refill_rate=settings.rate_limit_refill_per_second,
    )
    failed = await db.fail_stale_jobs(settings.stale_job_minutes)
    if failed:
        logger.warning("stale indexing jobs marked failed on startup", extra={"job_ids": failed})
    yield
    await db.close()


app = FastAPI(title="Codebase Intelligence Agent", version="0.1.0", lifespan=lifespan)
# Explicit origins only: with allow_credentials=True browsers send the session cookie cross-origin, and a
# wildcard origin would let any website make authenticated requests on a signed-in user's behalf.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
    expose_headers=["Retry-After"],
)
# Unauthenticated by design: /webhook is authenticated by its HMAC signature, /auth/* is the sign-in flow.
app.include_router(webhook_router)
app.include_router(auth_router)
app.include_router(github_repos_router)

_STATUS_FOR: list[tuple[type[CodeAgentError], int]] = [
    (AuthError, 401),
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
    visualization: dict[str, Any] | None = None  # set only for the architecture intent


async def _accessible_repo(db: PostgresClient, repo_id: UUID, user: SessionData) -> dict[str, Any]:
    repo = await db.get_repo(str(repo_id))
    await require_repo_access(repo["full_name"], user)
    return repo


@app.post("/api/repos/index", status_code=202)
async def trigger_indexing(
    body: IndexRequest, request: Request, user: SessionData = Depends(get_current_user),
) -> dict[str, Any]:
    # Only repos the user can read on GitHub may be indexed through their session.
    await require_repo_access(body.repo_full_name, user)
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
    # The repo browser's cached GitHub list may predate this repo's install; refetch on next open.
    await invalidate_user_repos(user.user_id)
    return {"repo_id": str(repo["id"]), "job_id": job_id, "status": "queued"}


@app.get("/api/repos")
async def list_repos(request: Request, user: SessionData = Depends(get_current_user)) -> list[dict[str, Any]]:
    # Filtered per user: listing every registered repo would leak the names of private repositories.
    repos = await request.app.state.db.list_repos()
    visible = await accessible_repo_names(user, [r["full_name"] for r in repos])
    return [r for r in repos if r["full_name"] in visible]


@app.get("/api/repos/{repo_id}/status")
async def repo_status(repo_id: UUID, request: Request, user: SessionData = Depends(get_current_user)) -> dict[str, Any]:
    db: PostgresClient = request.app.state.db
    repo = await _accessible_repo(db, repo_id, user)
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
async def query(
    body: QueryRequest,
    request: Request,
    user: SessionData = Depends(get_current_user),
    _: None = Depends(rate_limit_query),
) -> QueryResponse:
    await require_repo_access(body.repo_full_name, user)
    db: PostgresClient = request.app.state.db
    repo = await _queryable_repo(db, body.repo_full_name)
    started = time.perf_counter()
    result = await run_query(await vector_store(request), repo["full_name"], body.query)
    latency_ms = int((time.perf_counter() - started) * 1000)
    await db.record_query(str(repo["id"]), body.query, result["final_answer"], result["citations"], latency_ms)
    return QueryResponse(**result, latency_ms=latency_ms)


async def _queryable_repo(db: PostgresClient, full_name: str) -> dict[str, Any]:
    repo = await db.get_repo_by_full_name(full_name)
    if repo is None:
        raise RepoNotFoundError(f"{full_name} is not registered")
    if repo["indexed_at"] is None:
        raise RepoNotIndexedError("Repository not indexed yet")
    return repo


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


@app.post("/api/query/stream")
async def query_stream(
    body: QueryRequest,
    request: Request,
    user: SessionData = Depends(get_current_user),
    # Same bucket as /api/query: this is the endpoint the chat UI uses, and both spend the same LLM quota.
    _: None = Depends(rate_limit_query),
) -> StreamingResponse:
    """Server-Sent Events: `status` per agent stage, `token` per answer delta, then `done` (or `error`)."""
    await require_repo_access(body.repo_full_name, user)
    db: PostgresClient = request.app.state.db
    # Validate before the stream opens so these failures are ordinary HTTP errors, not SSE events.
    repo = await _queryable_repo(db, body.repo_full_name)
    store = await vector_store(request)

    async def events() -> AsyncIterator[str]:
        started = time.perf_counter()
        try:
            async for item in stream_query(store, repo["full_name"], body.query):
                if item["event"] == "done":
                    item["data"]["latency_ms"] = int((time.perf_counter() - started) * 1000)
                    await db.record_query(str(repo["id"]), body.query, item["data"]["final_answer"],
                                          item["data"]["citations"], item["data"]["latency_ms"])
                yield _sse(item["event"], item["data"])
        except CodeAgentError as exc:
            logger.error("streamed query failed", extra={"error_type": type(exc).__name__, "error": str(exc)})
            yield _sse("error", {"detail": str(exc), "error": type(exc).__name__})

    return StreamingResponse(
        events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _read_checkout_file(root: Path, relative: str) -> str | None:
    target = (root / relative).resolve()
    if ".git" in Path(relative).parts or not target.is_relative_to(root.resolve()) or not target.is_file():
        return None
    if target.stat().st_size > settings.max_file_size_bytes:
        return None
    return target.read_text(encoding="utf-8", errors="replace")


@app.get("/api/repos/{repo_id}/file")
async def repo_file(
    repo_id: UUID, path: str, request: Request, user: SessionData = Depends(get_current_user),
) -> dict[str, Any]:
    """A file from the indexed checkout, so citations open at exactly the code the answer was built from."""
    db: PostgresClient = request.app.state.db
    repo = await _accessible_repo(db, repo_id, user)
    content = await asyncio.to_thread(_read_checkout_file, checkout_dir(repo["owner"], repo["name"]), path)
    if content is None:
        raise HTTPException(status_code=404, detail=f"{path} not found in the indexed checkout")
    commit = await db.latest_indexed_commit(str(repo_id)) or repo["default_branch"]
    spec = spec_for_path(path)
    return {
        "path": path,
        "content": content,
        "language": spec.name if spec else "text",
        "commit_sha": commit,
        "github_url": f"{settings.github_web_url.rstrip('/')}/{repo['full_name']}/blob/{commit}/{path}",
    }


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
