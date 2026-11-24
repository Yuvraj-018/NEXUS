"""The signed-in user's GitHub repositories, split by whether this App is installed on them.

- The repo list comes from `GET /user/repos` with the user's own token, so it is exactly what GitHub
  shows that user (owned, collaborator and org repos), never more.
- "Installed" is decided from the App side: `GET /app/installations` with the App JWT, then
  `GET /installation/repositories` with each installation's token. Only installations whose account owns
  one of the user's repos are queried, so the cost scales with the user's orgs, not with every install.
- GitHub data is cached per user in Redis. A copy younger than five minutes is served as is; an older
  copy is kept for an hour and served only when GitHub rate-limits us. Index status is joined from
  Postgres on every request, so it is never stale.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from redis.exceptions import RedisError

from auth.dependencies import get_current_user
from auth.session import SessionData, get_redis
from core.config import get_settings
from core.exceptions import ConfigurationError, GitHubAuthError
from core.logging import get_logger
from github_app.auth import _app_headers, get_installation_token

logger = get_logger("github_app.user_repos")

router = APIRouter(prefix="/api/github", tags=["github"])

CACHE_PREFIX = "user_repos:"
FRESH_SECONDS = 300
STALE_FALLBACK_SECONDS = 3600
MAX_REPOS = 500
PER_PAGE = 100
_TIMEOUT_SECONDS = 15.0
_API_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
_REPO_NAME = re.compile(r"^[\w.-]+/[\w.-]+$")


class GitHubRateLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__(f"GitHub rate limit reached; retry in {retry_after}s")
        self.retry_after = retry_after


def cache_key(user_id: int) -> str:
    return f"{CACHE_PREFIX}{user_id}"


async def invalidate_user_repos(user_id: int) -> None:
    try:
        await get_redis().delete(cache_key(user_id))
    except RedisError as exc:
        logger.warning("could not invalidate repo cache", extra={"user_id": user_id, "error": str(exc)})


def _rate_limit_wait(response: httpx.Response) -> int | None:
    """Seconds until GitHub accepts requests again, or None if this response is not a rate limit."""
    if response.status_code not in (403, 429):
        return None
    if response.headers.get("retry-after"):
        return max(1, int(response.headers["retry-after"]))
    if response.headers.get("x-ratelimit-remaining") == "0":
        reset = int(response.headers.get("x-ratelimit-reset", time.time() + 60))
        return max(1, reset - int(time.time()))
    return None


async def _paginate(client: httpx.AsyncClient, url: str, headers: dict[str, str], params: dict[str, Any],
                    key: str | None = None, limit: int = MAX_REPOS) -> tuple[list[dict[str, Any]], bool]:
    """Follows Link: rel="next" until GitHub runs out of pages or `limit` items; returns (items, truncated)."""
    items: list[dict[str, Any]] = []
    next_url: str | None = url
    next_params: dict[str, Any] | None = params
    while next_url:
        response = await client.get(next_url, headers=headers, params=next_params)
        wait = _rate_limit_wait(response)
        if wait is not None:
            raise GitHubRateLimited(wait)
        if response.status_code == 401:
            raise HTTPException(status_code=401, detail="GitHub authorization expired; sign in again")
        if response.is_error:
            raise GitHubAuthError(f"GitHub {url} returned {response.status_code}")
        body = response.json()
        items.extend(body[key] if key else body)
        if len(items) >= limit:
            return items[:limit], bool(response.links.get("next")) or len(items) > limit
        # The next link already carries per_page/page, so params are not resent.
        next_url, next_params = response.links.get("next", {}).get("url"), None
    return items, False


async def _installed_repos(client: httpx.AsyncClient, owners: set[str]) -> dict[str, int]:
    """full_name (lowercase) → installation id, for installations whose account is one of `owners`."""
    installations, _ = await _paginate(client, f"{get_settings().github_api_url}/app/installations",
                                       _app_headers(), {"per_page": PER_PAGE}, limit=1000)
    installed: dict[str, int] = {}
    for inst in installations:
        if inst["account"]["login"].lower() not in owners:
            continue
        token = await get_installation_token(inst["id"])
        repos, _ = await _paginate(client, f"{get_settings().github_api_url}/installation/repositories",
                                   {**_API_HEADERS, "Authorization": f"Bearer {token}"}, {"per_page": PER_PAGE},
                                   key="repositories")
        installed.update({r["full_name"].lower(): inst["id"] for r in repos})
    return installed


def _summarise(repo: dict[str, Any]) -> dict[str, Any]:
    return {
        "full_name": repo["full_name"],
        "name": repo["name"],
        "owner": repo["owner"]["login"],
        "private": repo["private"],
        "language": repo.get("language"),
        "description": repo.get("description"),
        "updated_at": repo.get("pushed_at") or repo.get("updated_at"),
        "html_url": repo["html_url"],
        "default_branch": repo.get("default_branch"),
    }


async def _fetch_from_github(user: SessionData) -> dict[str, Any]:
    headers = {**_API_HEADERS, "Authorization": f"Bearer {user.github_access_token}"}
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
        repos, truncated = await _paginate(client, f"{get_settings().github_api_url}/user/repos", headers,
                                           {"per_page": PER_PAGE, "sort": "updated", "type": "all"})
        installed = await _installed_repos(client, {r["owner"]["login"].lower() for r in repos})
    logger.info("fetched user repos from GitHub",
                extra={"user_id": user.user_id, "repos": len(repos), "installed": len(installed)})
    return {"fetched_at": time.time(), "repos": [_summarise(r) for r in repos],
            "installed": installed, "truncated": truncated}


async def _read_cache(user_id: int) -> dict[str, Any] | None:
    try:
        raw = await get_redis().get(cache_key(user_id))
    except RedisError as exc:
        logger.warning("repo cache unavailable; asking GitHub", extra={"error": str(exc)})
        return None
    return json.loads(raw) if raw else None


async def _write_cache(user_id: int, snapshot: dict[str, Any]) -> None:
    try:
        await get_redis().set(cache_key(user_id), json.dumps(snapshot), ex=STALE_FALLBACK_SECONDS)
    except RedisError as exc:
        logger.warning("could not cache user repos", extra={"error": str(exc)})


@router.get("/repos")
async def list_github_repos(
    request: Request, refresh: bool = False, user: SessionData = Depends(get_current_user),
) -> dict[str, Any]:
    """`refresh=true` (the modal's Refresh button, e.g. after installing the App) skips the fresh copy."""
    snapshot = await _read_cache(user.user_id)
    source = "cache"
    if refresh or snapshot is None or time.time() - snapshot["fetched_at"] > FRESH_SECONDS:
        try:
            snapshot = await _fetch_from_github(user)
            source = "github"
            await _write_cache(user.user_id, snapshot)
        except GitHubRateLimited as exc:
            if snapshot is None:
                raise HTTPException(status_code=429, detail={"message": str(exc), "retry_after_seconds": exc.retry_after},
                                    headers={"Retry-After": str(exc.retry_after)}) from exc
            logger.warning("GitHub rate limit; serving stale repo list", extra={"user_id": user.user_id})
            source = "stale"

    indexed = {r["full_name"].lower(): r for r in await request.app.state.db.list_repos()}
    installed_ids: dict[str, int] = snapshot["installed"]
    installed: list[dict[str, Any]] = []
    available: list[dict[str, Any]] = []
    for repo in snapshot["repos"]:
        key = repo["full_name"].lower()
        row = indexed.get(key)
        entry = {
            **repo,
            "installation_id": installed_ids.get(key),
            "indexed": row is not None and row["indexed_at"] is not None,
            "repo_id": str(row["id"]) if row else None,
            "index_status": row["index_status"] if row else None,
            "chunk_count": row["chunk_count"] if row else 0,
        }
        (installed if key in installed_ids else available).append(entry)
    return {
        "installed": installed,
        "available": available,
        "source": source,
        "fetched_at": snapshot["fetched_at"],
        "truncated": snapshot["truncated"],
    }


_slug_from_api: str | None = None


async def _app_slug() -> str:
    """GITHUB_APP_SLUG when set; otherwise asked once from GET /app with the App JWT."""
    global _slug_from_api
    if get_settings().github_app_slug:
        return get_settings().github_app_slug
    if _slug_from_api is None:
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
                response = await client.get(f"{get_settings().github_api_url}/app", headers=_app_headers())
                response.raise_for_status()
        except httpx.HTTPError as exc:
            raise ConfigurationError(f"GITHUB_APP_SLUG is not set and GET /app failed: {exc}") from exc
        _slug_from_api = response.json()["slug"]
    return _slug_from_api


@router.get("/install-url")
async def install_url(
    repo_full_name: str = Query(..., max_length=200), _: SessionData = Depends(get_current_user),
) -> dict[str, str]:
    if not _REPO_NAME.match(repo_full_name):
        raise HTTPException(status_code=422, detail="repo_full_name must look like owner/name")
    # GitHub's install flow lets the user pick the account and repositories; it cannot preselect one repo.
    return {"url": f"{get_settings().github_web_url}/apps/{await _app_slug()}/installations/new",
            "repo_full_name": repo_full_name}
