from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path

from git import GitCommandError, InvalidGitRepositoryError, Repo

from core.config import get_settings
from core.exceptions import CloneError
from core.logging import get_logger

logger = get_logger("indexing.cloner")

_TOKEN_IN_URL = re.compile(r"x-access-token:[^@]+@")


def repo_root(owner: str, name: str) -> Path:
    """Per-repo state directory: source checkout lives in ./src, the code graph next to it."""
    return get_settings().repos_dir / owner / name


def checkout_dir(owner: str, name: str) -> Path:
    return repo_root(owner, name) / "src"


def _redact(text: str) -> str:
    return _TOKEN_IN_URL.sub("x-access-token:***@", text)


def _remote_url(full_name: str, token: str | None) -> str:
    web = get_settings().github_web_url.rstrip("/")
    if token is None:
        return f"{web}/{full_name}.git"
    scheme, host = web.split("://", 1)
    return f"{scheme}://x-access-token:{token}@{host}/{full_name}.git"


def _sync(full_name: str, branch: str, dest: Path, token: str | None) -> str:
    settings = get_settings()
    try:
        dest.mkdir(parents=True, exist_ok=True)
        repo = Repo(dest) if (dest / ".git").exists() else Repo.init(dest)
        # Abort transfers that stall (< 1KB/s for 60s) instead of hanging the worker on a dead connection;
        # never prompt for credentials. Fetching by URL keeps the token out of .git/config.
        with repo.git.custom_environment(
            GIT_TERMINAL_PROMPT="0", GIT_HTTP_LOW_SPEED_LIMIT="1000", GIT_HTTP_LOW_SPEED_TIME="60",
        ):
            repo.git.fetch("--depth=1", _remote_url(full_name, token), branch,
                           kill_after_timeout=settings.git_timeout_seconds)
        repo.git.reset("--hard", "FETCH_HEAD")
        repo.git.clean("-fdx")
        return repo.head.commit.hexsha
    except (GitCommandError, InvalidGitRepositoryError, OSError, ValueError) as exc:
        raise CloneError(_redact(f"git sync of {full_name}@{branch} failed: {exc}")) from None


async def remove_local_data(full_name: str) -> None:
    """Delete the checkout and code graph of a repo the App can no longer access."""
    owner, name = full_name.split("/", 1)
    root = repo_root(owner, name)
    if not root.exists():
        return
    try:
        await asyncio.to_thread(shutil.rmtree, root)
    except OSError as exc:
        raise CloneError(f"could not remove local data for {full_name}: {exc}") from exc


async def clone_or_pull(full_name: str, branch: str, token: str | None) -> tuple[Path, str]:
    """Shallow-sync the repo's branch to disk with retries; returns (checkout path, HEAD commit sha)."""
    settings = get_settings()
    owner, name = full_name.split("/", 1)
    dest = checkout_dir(owner, name)
    for attempt in range(1, settings.git_max_attempts + 1):
        try:
            sha = await asyncio.to_thread(_sync, full_name, branch, dest, token)
            logger.info("repo synced", extra={"full_name": full_name, "branch": branch, "commit_sha": sha})
            return dest, sha
        except CloneError as exc:
            if attempt == settings.git_max_attempts:
                raise
            delay = 5 * 2 ** (attempt - 1)
            logger.warning("git sync failed, retrying", extra={"attempt": attempt, "delay_s": delay, "error": str(exc)[:500]})
            await asyncio.sleep(delay)
    raise CloneError(f"git sync of {full_name} failed")
