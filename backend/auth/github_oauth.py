"""GitHub OAuth web flow using the GitHub App's own client credentials.

Because the client is the GitHub App (client ID `Iv…`), the user token it issues is a user-to-server
token: GitHub caps it at the App's permissions and at repositories the user can access where the App is
installed (plus public ones). The `scope` parameter is ignored for Apps; it matters only if a classic
OAuth App's credentials are configured instead.
"""
from __future__ import annotations

from dataclasses import dataclass

import httpx

from core.config import get_settings
from core.exceptions import AuthError, ConfigurationError
from core.logging import get_logger

logger = get_logger("auth.github_oauth")

_TIMEOUT_SECONDS = 10.0
_API_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}


@dataclass(frozen=True)
class GitHubUser:
    id: int
    login: str
    avatar_url: str
    name: str | None


def _client_credentials() -> tuple[str, str]:
    s = get_settings()
    if not s.github_client_id or not s.github_client_secret:
        raise ConfigurationError("GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET must be set for sign-in")
    return s.github_client_id, s.github_client_secret


async def exchange_code_for_token(code: str) -> str:
    client_id, client_secret = _client_credentials()
    s = get_settings()
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            # GitHub answers form-encoded unless asked for JSON.
            response = await client.post(
                f"{s.github_oauth_url}/access_token",
                headers={"Accept": "application/json"},
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": s.oauth_redirect_uri,
                },
            )
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise AuthError(f"could not reach GitHub to complete sign-in: {type(exc).__name__}") from exc
    if response.status_code != 200 or "error" in body:
        # The error description is GitHub's, safe to surface (e.g. "The code passed is incorrect or expired.").
        raise AuthError(f"GitHub rejected the sign-in: {body.get('error_description') or body.get('error') or response.status_code}")
    token = body.get("access_token")
    if not token:
        raise AuthError("GitHub returned no access token")
    return token


async def get_github_user(access_token: str) -> GitHubUser:
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{get_settings().github_api_url}/user",
                headers={**_API_HEADERS, "Authorization": f"Bearer {access_token}"},
            )
        if response.status_code != 200:
            raise AuthError(f"GitHub refused the user lookup ({response.status_code})")
        body = response.json()
        return GitHubUser(id=int(body["id"]), login=body["login"], avatar_url=body.get("avatar_url", ""), name=body.get("name"))
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise AuthError(f"could not load the GitHub profile: {type(exc).__name__}") from exc


async def revoke_token(access_token: str) -> None:
    """Best effort on logout: a token that leaked from anywhere stops working on GitHub too."""
    try:
        client_id, client_secret = _client_credentials()
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.request(
                "DELETE",
                f"{get_settings().github_api_url}/applications/{client_id}/token",
                headers=_API_HEADERS,
                auth=(client_id, client_secret),
                json={"access_token": access_token},
            )
        if response.status_code not in (204, 404):
            logger.warning("GitHub token revocation refused", extra={"status": response.status_code})
    except (httpx.HTTPError, ConfigurationError) as exc:
        logger.warning("GitHub token revocation failed", extra={"error": type(exc).__name__})
