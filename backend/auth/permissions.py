"""Per-repository authorization, decided by GitHub with the user's own token.

Security properties:
- The check calls GitHub *as the user*, so NEXUS can never grant more than GitHub itself does: a repo
  is readable here only if GitHub serves it to that user's token.
- Fail closed: network errors, timeouts, rate limiting and GitHub 5xx deny access and are not cached,
  so a transient outage cannot open a hole and does not lock users out for the cache lifetime either.
- Decisions are cached for 15 minutes per (user, repo), which bounds how long a revoked collaborator
  keeps access and keeps GitHub's rate limit out of the hot path.

Why only `GET /repos/{owner}/{repo}`: GitHub returns the repository to exactly the users who can read
it, whether as collaborators, through org teams, or because it is public, and 404 to everyone else so
private repos stay invisible. `GET .../collaborators/{username}` would add a
call without adding coverage: it misses team and public access, and needs push access to call at all.
"""
from __future__ import annotations

import asyncio
import enum

import httpx
from redis.exceptions import RedisError

from auth.session import SessionData, get_redis
from core.config import get_settings
from core.logging import get_logger

logger = get_logger("auth.permissions")

PERM_PREFIX = "perm:"
_TIMEOUT_SECONDS = 8.0
_LIST_CHECK_CONCURRENCY = 8


class Access(enum.Enum):
    ALLOWED = "allowed"
    DENIED = "denied"
    TOKEN_INVALID = "token_invalid"  # the user's GitHub token was revoked or expired
    UNKNOWN = "unknown"  # GitHub unreachable or rate-limited: deny, but do not cache


def _cache_key(user_id: int, repo_full_name: str) -> str:
    return f"{PERM_PREFIX}{user_id}:{repo_full_name.lower()}"


async def _ask_github(github_access_token: str, repo_full_name: str) -> Access:
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{get_settings().github_api_url}/repos/{repo_full_name}",
                headers={
                    "Authorization": f"Bearer {github_access_token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
    except httpx.HTTPError as exc:
        logger.error("repo permission check failed; denying", extra={"repo": repo_full_name, "error": type(exc).__name__})
        return Access.UNKNOWN

    if response.status_code == 200:
        # Serving the repo at all is the proof: GitHub returns private repos only to tokens that can read
        # them. The body's `permissions` describes a *user's* role and reads all-false for App tokens, so
        # it is deliberately not consulted.
        return Access.ALLOWED
    if response.status_code == 401:
        return Access.TOKEN_INVALID
    if response.status_code == 403 and response.headers.get("x-ratelimit-remaining") == "0":
        logger.warning("GitHub rate limit hit during permission check; denying", extra={"repo": repo_full_name})
        return Access.UNKNOWN
    if response.status_code in (403, 404):
        return Access.DENIED
    logger.error("unexpected GitHub status in permission check; denying",
                 extra={"repo": repo_full_name, "status": response.status_code})
    return Access.UNKNOWN


async def check_repo_access_detail(user_id: int, github_access_token: str, repo_full_name: str) -> Access:
    key = _cache_key(user_id, repo_full_name)
    redis = get_redis()
    try:
        cached = await redis.get(key)
    except RedisError as exc:
        logger.warning("permission cache unavailable; asking GitHub", extra={"error": str(exc)})
        cached = None
    if cached is not None:
        return Access.ALLOWED if cached == "1" else Access.DENIED

    decision = await _ask_github(github_access_token, repo_full_name)
    if decision in (Access.ALLOWED, Access.DENIED):
        try:
            await redis.set(key, "1" if decision is Access.ALLOWED else "0", ex=get_settings().permission_cache_seconds)
        except RedisError as exc:
            logger.warning("could not cache permission decision", extra={"error": str(exc)})
    return decision


async def check_repo_access(username: str, user_id: int, github_access_token: str, repo_full_name: str) -> bool:
    """True only when GitHub confirms the user can read the repo; every other outcome denies."""
    decision = await check_repo_access_detail(user_id, github_access_token, repo_full_name)
    if decision is not Access.ALLOWED:
        logger.info("repo access denied", extra={"username": username, "repo": repo_full_name, "reason": decision.value})
    return decision is Access.ALLOWED


async def accessible_repo_names(user: SessionData, repo_full_names: list[str]) -> set[str]:
    """The subset of repos the user can read; checks run concurrently but bounded on a cold cache."""
    gate = asyncio.Semaphore(_LIST_CHECK_CONCURRENCY)

    async def allowed(name: str) -> bool:
        async with gate:
            return await check_repo_access(user.username, user.user_id, user.github_access_token, name)

    decisions = await asyncio.gather(*(allowed(n) for n in repo_full_names))
    return {name for name, ok in zip(repo_full_names, decisions) if ok}
