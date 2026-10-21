from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TypeVar

from github import BadCredentialsException, Github, GithubException

from core.exceptions import GitHubAPIError, GitHubAuthError
from core.logging import get_logger
from github_app.auth import get_client, get_installation_token

logger = get_logger("github_app.client")

T = TypeVar("T")


class GitHubClient:
    """Runs blocking PyGithub calls off the event loop, refreshing the installation token once on 401."""

    def __init__(self, installation_id: int | None) -> None:
        self.installation_id = installation_id
        self._gh: Github | None = None

    async def _github(self, force_refresh: bool = False) -> Github:
        if self._gh is None or force_refresh:
            self._gh = await get_client(self.installation_id, force_refresh=force_refresh)
        return self._gh

    async def token(self) -> str | None:
        if self.installation_id is None:
            return None
        return await get_installation_token(self.installation_id)

    async def run(self, fn: Callable[[Github], T]) -> T:
        gh = await self._github()
        try:
            return await asyncio.to_thread(fn, gh)
        except BadCredentialsException:
            if self.installation_id is None:
                raise GitHubAuthError("GitHub rejected unauthenticated request")
            logger.warning("installation token rejected, refreshing", extra={"installation_id": self.installation_id})
            gh = await self._github(force_refresh=True)
            try:
                return await asyncio.to_thread(fn, gh)
            except BadCredentialsException as exc:
                raise GitHubAuthError(f"installation {self.installation_id} token invalid after refresh") from exc
            except GithubException as exc:
                raise GitHubAPIError(f"GitHub API error {exc.status}: {exc.data}") from exc
        except GithubException as exc:
            raise GitHubAPIError(f"GitHub API error {exc.status}: {exc.data}") from exc
