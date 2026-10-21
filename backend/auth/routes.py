"""GitHub sign-in: /auth/login → GitHub → /auth/callback → session cookie → frontend.

Security properties:
- CSRF on the OAuth callback is blocked twice: the `state` must exist in Redis (issued by us, single
  use via GETDEL, 10-minute TTL) and must equal the `oauth_state` cookie set on the browser that started
  the login. The second check stops "login CSRF", where a victim is made to finish an attacker's flow.
- The session cookie is HttpOnly (unreadable by JavaScript), SameSite=Lax (not sent on cross-site
  subrequests or POSTs), and Secure when SESSION_COOKIE_SECURE is on behind HTTPS.
- The cookie's max-age caps a session's absolute lifetime; the sliding Redis TTL caps idle time.
- Logout deletes the server-side session and revokes the GitHub token, so the old cookie and any copy of
  the token both stop working immediately.
- The GitHub token never leaves the backend: /auth/me returns identity only.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from redis.exceptions import RedisError

from auth.dependencies import SESSION_COOKIE, get_current_user
from auth.github_oauth import exchange_code_for_token, get_github_user, revoke_token
from auth.session import SessionData, create_session, delete_session, get_redis, get_session
from core.config import get_settings
from core.exceptions import AuthError, DatabaseError
from core.logging import get_logger

logger = get_logger("auth.routes")

router = APIRouter(prefix="/auth", tags=["auth"])

STATE_PREFIX = "state:"
STATE_COOKIE = "oauth_state"


def _frontend(path: str) -> str:
    return f"{get_settings().frontend_url.rstrip('/')}{path}"


def _set_cookie(response: RedirectResponse, key: str, value: str, max_age: int, path: str) -> None:
    response.set_cookie(
        key=key, value=value, max_age=max_age, path=path,
        httponly=True, samesite="lax", secure=get_settings().session_cookie_secure,
    )


def _sign_in_failed(reason: str) -> RedirectResponse:
    response = RedirectResponse(_frontend(f"/auth/callback?error={reason}"), status_code=303)
    response.delete_cookie(STATE_COOKIE, path="/auth")
    return response


@router.get("/login")
async def login() -> RedirectResponse:
    s = get_settings()
    if not s.github_client_id or not s.github_client_secret:
        return _sign_in_failed("not_configured")
    state = secrets.token_urlsafe(32)
    try:
        await get_redis().set(f"{STATE_PREFIX}{state}", "1", ex=s.oauth_state_ttl_seconds)
    except RedisError as exc:
        raise DatabaseError(f"session store unavailable: {exc}") from exc
    query = urlencode({
        "client_id": s.github_client_id,
        "redirect_uri": s.oauth_redirect_uri,
        "scope": s.oauth_scope,
        "state": state,
        "allow_signup": "false",
    })
    response = RedirectResponse(f"{s.github_oauth_url}/authorize?{query}", status_code=302)
    _set_cookie(response, STATE_COOKIE, state, s.oauth_state_ttl_seconds, path="/auth")
    return response


@router.get("/callback")
async def callback(
    request: Request, code: str | None = None, state: str | None = None, error: str | None = None,
) -> RedirectResponse:
    if error:
        # The user pressed "Cancel" on GitHub, or GitHub refused the request.
        return _sign_in_failed("access_denied" if error == "access_denied" else "github_error")
    if not code or not state:
        raise HTTPException(status_code=400, detail="Invalid or expired state token")
    try:
        issued = await get_redis().getdel(f"{STATE_PREFIX}{state}")
    except RedisError as exc:
        raise DatabaseError(f"session store unavailable: {exc}") from exc
    browser_state = request.cookies.get(STATE_COOKIE)
    if issued is None or browser_state is None or not secrets.compare_digest(browser_state, state):
        logger.warning("OAuth callback with invalid state",
                       extra={"client_ip": request.client.host if request.client else None})
        raise HTTPException(status_code=400, detail="Invalid or expired state token")

    try:
        token = await exchange_code_for_token(code)
        user = await get_github_user(token)
    except AuthError as exc:
        logger.warning("GitHub sign-in failed", extra={"error": str(exc)})
        return _sign_in_failed("github_error")

    previous = request.cookies.get(SESSION_COOKIE)
    if previous:
        await delete_session(previous)
    session_id = await create_session(SessionData(
        user_id=user.id,
        username=user.login,
        avatar_url=user.avatar_url,
        github_access_token=token,
        created_at=datetime.now(timezone.utc).isoformat(),
    ))
    response = RedirectResponse(_frontend("/auth/callback"), status_code=303)
    _set_cookie(response, SESSION_COOKIE, session_id, get_settings().session_ttl_seconds, path="/")
    response.delete_cookie(STATE_COOKIE, path="/auth")
    logger.info("user signed in", extra={"user_id": user.id, "username": user.login})
    return response


@router.get("/logout")
async def logout(request: Request) -> RedirectResponse:
    session_id = request.cookies.get(SESSION_COOKIE)
    if session_id:
        session = await get_session(session_id)
        if session is not None:
            await revoke_token(session.github_access_token)
        await delete_session(session_id)
    response = RedirectResponse(_frontend("/login"), status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax", secure=get_settings().session_cookie_secure)
    return response


@router.get("/me")
async def me(current_user: SessionData = Depends(get_current_user)) -> dict[str, Any]:
    return {"user_id": current_user.user_id, "username": current_user.username, "avatar_url": current_user.avatar_url}
