from __future__ import annotations

import asyncio
import time
from datetime import datetime
from functools import lru_cache

import httpx
from github import Auth, Github
from jose import jwt
from jose.exceptions import JOSEError

from core.config import get_settings
from core.exceptions import ConfigurationError, GitHubAuthError
from core.logging import get_logger

logger = get_logger("github_app.auth")

# GitHub rejects App JWTs whose exp is more than 10 minutes ahead; iat is backdated 60s
# for clock drift, so exp stays at +9 minutes to keep the total window under the limit.
_JWT_BACKDATE_SECONDS = 60
_JWT_LIFETIME_SECONDS = 540
# Refresh installation tokens this long before GitHub expires them (tokens live 1 hour).
_TOKEN_REFRESH_MARGIN_SECONDS = 300

_token_cache: dict[int, tuple[str, float]] = {}
# Keyed by event loop too: Celery runs each task in a fresh asyncio.run() loop, and a lock
# created on one loop cannot be awaited on another.
_token_locks: dict[tuple[int, int], asyncio.Lock] = {}


@lru_cache
def _private_key() -> str:
    path = get_settings().github_app_private_key_path
    try:
        return path.read_text()
    except OSError as exc:
        raise ConfigurationError(f"cannot read GitHub App private key at {path}: {exc}") from exc


def generate_jwt() -> str:
    settings = get_settings()
    if not settings.github_app_id:
        raise ConfigurationError("GITHUB_APP_ID is not set")
    now = int(time.time())
    claims = {
        "iat": now - _JWT_BACKDATE_SECONDS,
        "exp": now + _JWT_LIFETIME_SECONDS,
        "iss": settings.github_app_id,
    }
    try:
        return jwt.encode(claims, _private_key(), algorithm="RS256")
    except JOSEError as exc:
        raise GitHubAuthError(f"failed to sign GitHub App JWT: {exc}") from exc


def _app_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {generate_jwt()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


async def get_installation_token(installation_id: int, force_refresh: bool = False) -> str:
    lock = _token_locks.setdefault((id(asyncio.get_running_loop()), installation_id), asyncio.Lock())
    async with lock:
        cached = _token_cache.get(installation_id)
        if cached and not force_refresh and cached[1] - time.time() > _TOKEN_REFRESH_MARGIN_SECONDS:
            return cached[0]

        url = f"{get_settings().github_api_url}/app/installations/{installation_id}/access_tokens"
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.post(url, headers=_app_headers())
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            logger.error(
                "installation token exchange rejected",
                extra={"installation_id": installation_id, "status": exc.response.status_code},
            )
            raise GitHubAuthError(
                f"GitHub rejected token exchange for installation {installation_id}: {exc.response.status_code}"
            ) from exc
        except httpx.HTTPError as exc:
            raise GitHubAuthError(f"GitHub token exchange failed: {exc}") from exc

        body = response.json()
        expires_at = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00")).timestamp()
        _token_cache[installation_id] = (body["token"], expires_at)
        return body["token"]


async def get_repo_installation_id(full_name: str) -> int | None:
    """Installation of this App on a repo, or None if the App is not installed there."""
    url = f"{get_settings().github_api_url}/repos/{full_name}/installation"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(url, headers=_app_headers())
    except httpx.HTTPError as exc:
        raise GitHubAuthError(f"installation lookup failed: {exc}") from exc
    if response.status_code == 404:
        return None
    if response.is_error:
        raise GitHubAuthError(f"installation lookup for {full_name} returned {response.status_code}")
    return int(response.json()["id"])


async def get_client(installation_id: int | None, force_refresh: bool = False) -> Github:
    """Authenticated PyGithub instance; unauthenticated (public, rate-limited) when installation_id is None."""
    s = get_settings()
    options = {"base_url": s.github_api_url, "timeout": s.github_timeout_seconds, "retry": s.github_max_retries}
    if installation_id is None:
        return Github(**options)
    token = await get_installation_token(installation_id, force_refresh=force_refresh)
    return Github(auth=Auth.Token(token), **options)
