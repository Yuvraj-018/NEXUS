from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any

from core.exceptions import CloneError, CodeAgentError, GitHubAPIError, ParseError
from core.logging import get_logger, repo_id_ctx
from github_app.auth import get_installation_token
from github_app.client import GitHubClient
from indexing.chunker import CodeChunk, ImportInfo, extract_chunks
from indexing.cloner import clone_or_pull
from indexing.embedder import embed_chunks, embedding_text
from indexing.graph_builder import build_graph
from indexing.walker import walk_repo
from storage.chromadb_client import VectorStore
from storage.graph_db import GraphDB
from storage.postgres_client import PostgresClient

logger = get_logger("indexing.pipeline")


def extract_repo(root: Path, full_name: str) -> tuple[list[CodeChunk], dict[str, list[ImportInfo]], int]:
    """CPU-bound parse of every supported file. Unparseable files are skipped, never fatal."""
    chunks: list[CodeChunk] = []
    imports_by_file: dict[str, list[ImportInfo]] = {}
    skipped = 0
    for source_file in walk_repo(root):
        path = source_file.relative_path
        try:
            source = source_file.absolute_path.read_bytes().decode("utf-8")
        except (UnicodeDecodeError, OSError) as exc:
            logger.warning("unreadable file skipped", extra={"file_path": path, "error": str(exc)})
            skipped += 1
            continue
        try:
            extraction = extract_chunks(full_name, path, source, source_file.spec)
        except (ParseError, ValueError, RecursionError) as exc:
            logger.warning("unparseable file skipped", extra={"file_path": path, "error": str(exc)})
            skipped += 1
            continue
        if extraction.has_syntax_errors:
            logger.warning("file has syntax errors; indexed tolerant parse", extra={"file_path": path})
        chunks.extend(extraction.chunks)
        imports_by_file[path] = extraction.imports

    unique: dict[str, CodeChunk] = {}
    for chunk in chunks:
        unique.setdefault(chunk.chunk_id, chunk)
    return list(unique.values()), imports_by_file, skipped


async def _resolve_default_branch(gh: GitHubClient, repo: dict[str, Any]) -> str:
    try:
        return await gh.run(lambda g: g.get_repo(repo["full_name"]).default_branch)
    except GitHubAPIError as exc:
        logger.warning("default branch lookup failed, using stored value", extra={"error": str(exc)})
        return repo["default_branch"]


async def _sync_checkout(gh: GitHubClient, full_name: str, branch: str) -> tuple[Path, str]:
    try:
        return await clone_or_pull(full_name, branch, await gh.token())
    except CloneError:
        if gh.installation_id is None:
            raise
        # A token can expire between issuance and use on long queues; refresh once and retry.
        logger.warning("clone failed, retrying with refreshed installation token")
        token = await get_installation_token(gh.installation_id, force_refresh=True)
        return await clone_or_pull(full_name, branch, token)


async def _index(db: PostgresClient, repo: dict[str, Any]) -> tuple[str, int]:
    full_name = repo["full_name"]
    gh = GitHubClient(repo["installation_id"])

    branch = await _resolve_default_branch(gh, repo)
    if branch != repo["default_branch"]:
        await db.set_default_branch(str(repo["id"]), branch)
    root, commit_sha = await _sync_checkout(gh, full_name, branch)

    chunks, imports_by_file, skipped = await asyncio.to_thread(extract_repo, root, full_name)
    logger.info("chunks extracted", extra={"chunks": len(chunks), "files": len(imports_by_file), "skipped": skipped})

    store = await VectorStore.connect()
    existing = await store.existing_hashes(full_name)
    hashes = [hashlib.sha256(embedding_text(c).encode("utf-8")).hexdigest() for c in chunks]
    changed = [(c, h) for c, h in zip(chunks, hashes) if existing.get(c.chunk_id) != h]
    if changed:
        changed_chunks = [c for c, _ in changed]
        embeddings = await embed_chunks(changed_chunks)
        await store.upsert_chunks(full_name, changed_chunks, embeddings, [h for _, h in changed])
    stale = sorted(set(existing) - {c.chunk_id for c in chunks})
    await store.delete_ids(full_name, stale)
    logger.info(
        "vector store synced",
        extra={"embedded": len(changed), "unchanged": len(chunks) - len(changed), "deleted": len(stale)},
    )

    async with GraphDB.open(full_name, create=True) as graph:
        await build_graph(graph, chunks, imports_by_file)

    return commit_sha, len(chunks)


async def run_indexing_pipeline(repo_id: str, job_id: str) -> dict[str, Any]:
    ctx_token = repo_id_ctx.set(repo_id)
    try:
        async with PostgresClient.session() as db:
            repo = await db.get_repo(repo_id)
            # Serialise runs per repo: a burst of pushes queues behind the active job instead of
            # interleaving writes to the same collection and graph file.
            async with db.repo_lock(repo_id):
                await db.start_job(job_id)
                await db.set_repo_status(repo_id, "indexing")
                try:
                    commit_sha, chunk_count = await _index(db, repo)
                except CodeAgentError as exc:
                    logger.error("indexing failed", extra={"job_id": job_id, "error": str(exc)})
                    await db.fail_job(job_id, f"{type(exc).__name__}: {exc}")
                    await db.set_repo_status(repo_id, "failed")
                    raise
                except Exception as exc:
                    logger.exception("indexing crashed", extra={"job_id": job_id})
                    await db.fail_job(job_id, f"unexpected {type(exc).__name__}: {exc}")
                    await db.set_repo_status(repo_id, "failed")
                    raise
                await db.complete_job(job_id, commit_sha)
                await db.mark_repo_indexed(repo_id, chunk_count)
                logger.info("indexing complete", extra={"job_id": job_id, "chunks": chunk_count, "commit_sha": commit_sha})
                return {"repo_id": repo_id, "job_id": job_id, "commit_sha": commit_sha, "chunk_count": chunk_count}
    finally:
        repo_id_ctx.reset(ctx_token)
