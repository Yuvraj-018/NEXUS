from __future__ import annotations

from fastapi import Depends, HTTPException, Request

from auth.permissions import Access, check_repo_access_detail
from auth.session import SessionData, get_session

# HTTP-only: page JavaScript can never read the session ID, so an XSS bug cannot exfiltrate it.
SESSION_COOKIE = "session_id"


async def get_current_user(request: Request) -> SessionData:
    session_id = request.cookies.get(SESSION_COOKIE)
    if not session_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    session = await get_session(session_id)
    if session is None:
        raise HTTPException(status_code=401, detail="Session expired")
    return session


async def require_repo_access(repo_full_name: str, current_user: SessionData = Depends(get_current_user)) -> SessionData:
    """Usable as a dependency (repo name in the query string) or awaited directly with a body or path value.

    Authorization runs before any lookup of the repo, so a 403 reveals nothing about whether NEXUS has
    indexed a private repository the caller cannot see.
    """
    decision = await check_repo_access_detail(current_user.user_id, current_user.github_access_token, repo_full_name)
    if decision is Access.TOKEN_INVALID:
        raise HTTPException(status_code=401, detail="GitHub authorization expired; sign in again")
    if decision is not Access.ALLOWED:
        raise HTTPException(status_code=403, detail="You do not have access to this repository")
    return current_user
