from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request

from core.config import get_settings
from core.exceptions import WebhookSignatureError
from core.logging import get_logger
from storage.postgres_client import PostgresClient
from tasks.celery_app import (
    generate_pr_description_task, index_repo_task, purge_repo_task, respond_to_mention_task,
)

logger = get_logger("github_app.webhooks")

router = APIRouter()


def verify_signature(payload: bytes, signature_header: str | None, secret: str) -> None:
    if not secret:
        raise WebhookSignatureError("GITHUB_WEBHOOK_SECRET is not configured")
    if not signature_header or not signature_header.startswith("sha256="):
        raise WebhookSignatureError("missing X-Hub-Signature-256 header")
    expected = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature_header):
        raise WebhookSignatureError("signature mismatch")


def extract_question(body: str, mention: str) -> str | None:
    idx = body.lower().find(mention.lower())
    if idx == -1:
        return None
    question = body[idx + len(mention):].strip()
    return question or None


async def _enqueue(task: Any, *args: Any) -> None:
    # Celery's publish is a blocking Redis call; keep it off the event loop.
    await asyncio.to_thread(task.delay, *args)


async def _queue_indexing(db: PostgresClient, repo: dict[str, Any], triggered_by: str, commit_sha: str | None) -> str:
    job_id = await db.create_job(str(repo["id"]), triggered_by, commit_sha)
    await _enqueue(index_repo_task, str(repo["id"]), job_id)
    return job_id


async def handle_installation(db: PostgresClient, payload: dict[str, Any]) -> dict[str, Any]:
    installation_id = payload["installation"]["id"]
    repositories = payload.get("repositories") or payload.get("repositories_added") or []
    jobs = []
    for r in repositories:
        repo = await db.upsert_repo(r["id"], r["full_name"], installation_id)
        jobs.append(await _queue_indexing(db, repo, "install", None))
    logger.info("installation registered", extra={"installation_id": installation_id, "repos": len(jobs)})
    return {"queued_jobs": jobs}


async def handle_removal(db: PostgresClient, payload: dict[str, Any], whole_installation: bool) -> dict[str, Any]:
    """Access revoked: drop the repo rows now and purge vectors, graph and checkout in the background,
    so code from a private repo is no longer stored or answerable."""
    installation_id = payload["installation"]["id"]
    removed = payload.get("repositories_removed") or payload.get("repositories") or []
    deleted = await db.delete_repos([r["id"] for r in removed], installation_id if whole_installation else None)
    for repo_id, full_name in deleted:
        await _enqueue(purge_repo_task, repo_id, full_name)
    logger.info("repositories removed", extra={"installation_id": installation_id, "repos": len(deleted)})
    return {"purged": [full_name for _, full_name in deleted]}


async def handle_push(db: PostgresClient, payload: dict[str, Any]) -> dict[str, Any]:
    r = payload["repository"]
    if payload.get("ref") != f"refs/heads/{r['default_branch']}" or payload.get("deleted"):
        return {"ignored": "push not to default branch"}
    repo = await db.upsert_repo(r["id"], r["full_name"], payload["installation"]["id"], r["default_branch"])
    job_id = await _queue_indexing(db, repo, "push", payload.get("after"))
    return {"queued_job": job_id}


async def handle_pull_request(db: PostgresClient, payload: dict[str, Any]) -> dict[str, Any]:
    if payload["action"] not in {"opened", "synchronize", "reopened"}:
        return {"ignored": f"pull_request.{payload['action']}"}
    r = payload["repository"]
    installation_id = payload["installation"]["id"]
    await db.upsert_repo(r["id"], r["full_name"], installation_id, r["default_branch"])
    await _enqueue(generate_pr_description_task, r["full_name"], payload["number"], installation_id)
    return {"queued": "pr_description"}


async def handle_comment(payload: dict[str, Any], kind: str) -> dict[str, Any]:
    if payload["action"] != "created":
        return {"ignored": f"{kind}.{payload['action']}"}
    comment = payload["comment"]
    if comment["user"]["type"] == "Bot":
        return {"ignored": "comment by bot"}
    question = extract_question(comment["body"], get_settings().bot_mention)
    if question is None:
        return {"ignored": "no mention"}
    number = payload["issue"]["number"] if kind == "issue_comment" else payload["pull_request"]["number"]
    await _enqueue(
        respond_to_mention_task,
        payload["repository"]["full_name"],
        number,
        comment["id"],
        question,
        payload["installation"]["id"],
        kind,
    )
    return {"queued": "mention_reply"}


@router.post("/webhook")
async def github_webhook(
    request: Request,
    x_github_event: str = Header(...),
    x_hub_signature_256: str | None = Header(default=None),
) -> dict[str, Any]:
    body = await request.body()
    try:
        verify_signature(body, x_hub_signature_256, get_settings().github_webhook_secret)
    except WebhookSignatureError as exc:
        logger.warning(
            "webhook signature rejected",
            extra={
                "client_ip": request.client.host if request.client else None,
                "payload_sha256": hashlib.sha256(body).hexdigest(),
                "reason": str(exc),
            },
        )
        raise HTTPException(status_code=401, detail="invalid signature") from exc

    payload = json.loads(body)
    db: PostgresClient = request.app.state.db
    action = payload.get("action")

    if x_github_event == "installation" and action == "created":
        return await handle_installation(db, payload)
    if x_github_event == "installation_repositories" and action == "added":
        return await handle_installation(db, payload)
    if x_github_event == "installation" and action == "deleted":
        return await handle_removal(db, payload, whole_installation=True)
    if x_github_event == "installation_repositories" and action == "removed":
        return await handle_removal(db, payload, whole_installation=False)
    if x_github_event == "push":
        return await handle_push(db, payload)
    if x_github_event == "pull_request":
        return await handle_pull_request(db, payload)
    if x_github_event in {"issue_comment", "pull_request_review_comment"}:
        return await handle_comment(payload, x_github_event)
    if x_github_event == "ping":
        return {"pong": True}
    return {"ignored": f"{x_github_event}.{action}"}
