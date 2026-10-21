from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from celery import Celery, signals

from agent.graph import run_query
from core.config import get_settings
from core.exceptions import CodeAgentError, GitHubAPIError, GitHubAuthError, LLMError, RepoNotIndexedError
from core.logging import get_logger, repo_id_ctx, setup_logging
from github_app.client import GitHubClient
from indexing.cloner import remove_local_data
from indexing.pipeline import run_indexing_pipeline
from pr_generator.description_writer import run_pr_description
from storage.chromadb_client import VectorStore
from storage.postgres_client import PostgresClient

settings = get_settings()
logger = get_logger("tasks.celery")

celery_app = Celery("codeagent", broker=settings.redis_url, backend=settings.redis_url)
celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    # Long indexing jobs: ack only after completion so a killed worker's job is redelivered,
    # and never prefetch a second long job behind a running one.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_time_limit=3600,
    result_expires=86400,
    worker_hijack_root_logger=False,
    broker_connection_retry_on_startup=True,
)

_CITATION = re.compile(r"\[([^\[\]\s]+?):(\d+)-(\d+)\]")
NOT_INDEXED_REPLY = "Repository not indexed yet. Please wait for indexing to complete."


@signals.setup_logging.connect
def _configure_logging(**_: Any) -> None:
    setup_logging(settings.log_level)


@signals.worker_ready.connect
def _on_worker_ready(**_: Any) -> None:
    cleanup_stale_jobs_task.delay()


def format_answer_for_github(answer: str, repo_full_name: str, ref: str) -> str:
    base = f"{settings.github_web_url.rstrip('/')}/{repo_full_name}/blob/{ref}"

    def link(match: re.Match[str]) -> str:
        path, start, end = match.groups()
        return f"[{path}#L{start}-L{end}]({base}/{path}#L{start}-L{end})"

    return _CITATION.sub(link, answer)


async def respond_to_mention(
    repo_full_name: str, number: int, comment_id: int, question: str, installation_id: int, kind: str
) -> dict[str, Any]:
    gh = GitHubClient(installation_id)
    started = time.perf_counter()
    async with PostgresClient.session() as db:
        repo = await db.get_repo_by_full_name(repo_full_name)
        ctx_token = repo_id_ctx.set(str(repo["id"]) if repo else None)
        try:
            result: dict[str, Any] | None = None
            if repo is None or repo["index_status"] != "complete":
                body = NOT_INDEXED_REPLY
            else:
                try:
                    store = await VectorStore.connect()
                    result = await run_query(store, repo_full_name, question)
                    ref = await db.latest_indexed_commit(str(repo["id"])) or repo["default_branch"]
                    body = f"> {question}\n\n{format_answer_for_github(result['final_answer'], repo_full_name, ref)}"
                except RepoNotIndexedError:
                    body = NOT_INDEXED_REPLY
                except LLMError as exc:
                    logger.error("agent failed to answer mention", extra={"error": str(exc)})
                    body = "Sorry, I couldn't generate an answer right now (language model unavailable). Please try again later."

            def post(g: Any) -> int:
                gh_repo = g.get_repo(repo_full_name)
                if kind == "pull_request_review_comment":
                    return gh_repo.get_pull(number).create_review_comment_reply(comment_id, body).id
                return gh_repo.get_issue(number).create_comment(body).id

            reply_id = await gh.run(post)
            if repo is not None and result is not None:
                await db.record_query(str(repo["id"]), question, result["final_answer"], result["citations"],
                                      int((time.perf_counter() - started) * 1000))
            logger.info("mention answered", extra={"issue": number, "reply_id": reply_id})
            return {"reply_id": reply_id}
        finally:
            repo_id_ctx.reset(ctx_token)


@celery_app.task(name="index_repo")
def index_repo_task(repo_id: str, job_id: str) -> dict[str, Any]:
    return asyncio.run(run_indexing_pipeline(repo_id, job_id))


@celery_app.task(
    name="generate_pr_description",
    autoretry_for=(GitHubAPIError, GitHubAuthError),
    retry_backoff=True,
    max_retries=3,
)
def generate_pr_description_task(repo_full_name: str, pr_number: int, installation_id: int) -> dict[str, Any]:
    return asyncio.run(run_pr_description(repo_full_name, pr_number, installation_id))


@celery_app.task(name="respond_to_mention", autoretry_for=(GitHubAPIError,), retry_backoff=True, max_retries=2)
def respond_to_mention_task(
    repo_full_name: str, number: int, comment_id: int, question: str, installation_id: int,
    kind: str = "issue_comment",
) -> dict[str, Any]:
    return asyncio.run(respond_to_mention(repo_full_name, number, comment_id, question, installation_id, kind))


async def purge_repo(repo_id: str, full_name: str) -> None:
    async with PostgresClient.session(max_size=2) as db:
        # Same lock as indexing: an in-flight job for this repo finishes before its data is purged,
        # so it cannot recreate the collection afterwards.
        async with db.repo_lock(repo_id):
            store = await VectorStore.connect()
            await store.delete_collection(full_name)
            await remove_local_data(full_name)
    logger.info("repo data purged", extra={"repo_id": repo_id, "full_name": full_name})


@celery_app.task(name="purge_repo")
def purge_repo_task(repo_id: str, full_name: str) -> None:
    asyncio.run(purge_repo(repo_id, full_name))


@celery_app.task(name="cleanup_stale_jobs")
def cleanup_stale_jobs_task() -> list[str]:
    async def run() -> list[str]:
        async with PostgresClient.session(max_size=1) as db:
            failed = await db.fail_stale_jobs(settings.stale_job_minutes)
        if failed:
            logger.warning("stale indexing jobs marked failed", extra={"job_ids": failed})
        return failed

    try:
        return asyncio.run(run())
    except CodeAgentError as exc:
        logger.error("stale job cleanup failed", extra={"error": str(exc)})
        return []
