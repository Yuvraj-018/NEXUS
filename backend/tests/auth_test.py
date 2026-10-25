"""Isolation tests for the auth module against live Redis and the GitHub API.

Run inside the backend container:  docker compose exec backend python -m tests.auth_test
Mounts only the auth router (plus one protected probe route) on a throwaway app, so nothing in main.py
is exercised. Uses an App installation token where a user token is needed, and a negative user ID so
cache keys never collide with real users.
"""
from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi import Depends, FastAPI

from auth.dependencies import SESSION_COOKIE, get_current_user, require_repo_access
from auth.permissions import Access, check_repo_access, check_repo_access_detail
from auth.routes import STATE_COOKIE, STATE_PREFIX, router
from auth.session import SESSION_PREFIX, SessionData, create_session, delete_session, get_redis, get_session
from core.config import get_settings
from github_app.auth import get_installation_token

TEST_USER_ID = -4242
PRIVATE_INSTALLED_REPO = "Yuvraj-018/NEXUS"
PUBLIC_REPO = "psf/requests"
MISSING_REPO = "Yuvraj-018/this-repo-does-not-exist-7f3a"


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""


results: list[Check] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    results.append(Check(name, bool(condition), detail))


def build_app() -> FastAPI:
    app = FastAPI()
    app.include_router(router)

    @app.get("/probe")
    async def probe(user: SessionData = Depends(get_current_user)) -> dict:
        return {"user": user.username}

    @app.get("/probe/repo")
    async def probe_repo(user: SessionData = Depends(require_repo_access)) -> dict:
        return {"user": user.username}

    return app


async def installation_token() -> str:
    async with httpx.AsyncClient(timeout=20) as client:
        from github_app.auth import _app_headers
        installations = (await client.get(f"{get_settings().github_api_url}/app/installations", headers=_app_headers())).json()
    return await get_installation_token(installations[0]["id"])


async def test_sessions(token: str) -> None:
    redis = get_redis()
    sid = await create_session(SessionData(TEST_USER_ID, "auth-test", "https://avatars/x", token, "2026-01-01T00:00:00+00:00"))
    raw = await redis.get(f"{SESSION_PREFIX}{sid}")
    check("session stored server-side under session:{id}", raw is not None)
    check("GitHub token encrypted at rest (not in raw Redis value)", token not in (raw or ""), "raw value holds ciphertext only")
    loaded = await get_session(sid)
    check("session round-trips", loaded is not None and loaded.github_access_token == token and loaded.username == "auth-test")
    await redis.expire(f"{SESSION_PREFIX}{sid}", 60)
    await get_session(sid)
    ttl = await redis.ttl(f"{SESSION_PREFIX}{sid}")
    check("sliding TTL refreshed on read", ttl > 28000, f"ttl after read = {ttl}s")
    await delete_session(sid)
    check("deleted session is gone", await get_session(sid) is None)
    await delete_session(sid)
    check("deleting twice is silent", True)
    check("oversized / empty session IDs rejected", await get_session("x" * 500) is None and await get_session("") is None)


async def test_routes(token: str) -> None:
    app = build_app()
    redis = get_redis()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r = await client.get("/auth/login")
        location = r.headers.get("location", "")
        params = parse_qs(urlparse(location).query)
        state = params.get("state", [""])[0]
        check("/auth/login redirects to GitHub authorize", r.status_code == 302 and location.startswith("https://github.com/login/oauth/authorize"), location[:80])
        check("authorize URL carries client_id and redirect_uri",
              params.get("client_id") == [get_settings().github_client_id] and params.get("redirect_uri") == [get_settings().oauth_redirect_uri])
        check("state stored in Redis with 10-minute TTL", 0 < await redis.ttl(f"{STATE_PREFIX}{state}") <= 600)
        state_cookie = r.headers.get("set-cookie", "")
        check("state bound to browser via HttpOnly cookie", "oauth_state=" in state_cookie and "HttpOnly" in state_cookie and "Path=/auth" in state_cookie)

        r = await client.get("/auth/callback", params={"code": "x"})
        check("callback without state → 400", r.status_code == 400)
        r = await client.get("/auth/callback", params={"code": "x", "state": "never-issued"}, cookies={STATE_COOKIE: "never-issued"})
        check("callback with unknown state → 400", r.status_code == 400)

        await redis.set(f"{STATE_PREFIX}victim-state", "1", ex=600)
        r = await client.get("/auth/callback", params={"code": "x", "state": "victim-state"}, cookies={STATE_COOKIE: "attacker-state"})
        check("callback with state not matching browser cookie → 400 (login CSRF)", r.status_code == 400)
        check("state is single use (consumed even on failure)", await redis.get(f"{STATE_PREFIX}victim-state") is None)

        r = await client.get("/auth/callback", params={"error": "access_denied"})
        check("user cancelling on GitHub → frontend error page", r.status_code == 303 and r.headers["location"].endswith("/auth/callback?error=access_denied"))

        await redis.set(f"{STATE_PREFIX}good-state", "1", ex=600)
        r = await client.get("/auth/callback", params={"code": "invalid-code", "state": "good-state"}, cookies={STATE_COOKIE: "good-state"})
        check("valid state + bad code → GitHub rejects → frontend error, no session",
              r.status_code == 303 and "error=github_error" in r.headers["location"] and "session_id=" not in r.headers.get("set-cookie", ""),
              r.headers.get("location", ""))

        r = await client.get("/probe")
        check("protected route without cookie → 401 Not authenticated", r.status_code == 401 and r.json()["detail"] == "Not authenticated")
        r = await client.get("/probe", cookies={SESSION_COOKIE: "forged-session-id"})
        check("protected route with forged cookie → 401 Session expired", r.status_code == 401 and r.json()["detail"] == "Session expired")

        sid = await create_session(SessionData(TEST_USER_ID, "auth-test", "https://avatars/x", token, "2026-01-01T00:00:00+00:00"))
        cookies = {SESSION_COOKIE: sid}
        r = await client.get("/probe", cookies=cookies)
        check("protected route with valid session → 200", r.status_code == 200)
        r = await client.get("/auth/me", cookies=cookies)
        body = r.json()
        check("/auth/me returns identity only, never the token",
              r.status_code == 200 and set(body) == {"user_id", "username", "avatar_url"} and token not in json.dumps(body))
        r = await client.get("/probe/repo", params={"repo_full_name": PRIVATE_INSTALLED_REPO}, cookies=cookies)
        check("require_repo_access allows a readable repo", r.status_code == 200)
        r = await client.get("/probe/repo", params={"repo_full_name": MISSING_REPO}, cookies=cookies)
        check("require_repo_access → 403 for an unreadable repo", r.status_code == 403)

        r = await client.get("/auth/logout", cookies=cookies)
        cleared = r.headers.get("set-cookie", "")
        check("logout redirects to /login and clears the cookie",
              r.status_code == 303 and r.headers["location"].endswith("/login") and 'session_id=""' in cleared and "Max-Age=0" in cleared, cleared[:90])
        check("logout deleted the server-side session", await redis.get(f"{SESSION_PREFIX}{sid}") is None)
        r = await client.get("/probe", cookies=cookies)
        check("old cookie rejected after logout → 401", r.status_code == 401)


async def test_permissions(token: str) -> None:
    redis = get_redis()
    for repo in (PRIVATE_INSTALLED_REPO, PUBLIC_REPO, MISSING_REPO):
        await redis.delete(f"perm:{TEST_USER_ID}:{repo.lower()}")

    check("private repo where App is installed → allowed",
          await check_repo_access("auth-test", TEST_USER_ID, token, PRIVATE_INSTALLED_REPO))
    check("public repo → allowed", await check_repo_access("auth-test", TEST_USER_ID, token, PUBLIC_REPO))
    check("missing / invisible repo → denied", not await check_repo_access("auth-test", TEST_USER_ID, token, MISSING_REPO))
    allowed_key = f"perm:{TEST_USER_ID}:{PRIVATE_INSTALLED_REPO.lower()}"
    denied_key = f"perm:{TEST_USER_ID}:{MISSING_REPO.lower()}"
    check("decisions cached as '1' / '0' for 15 minutes",
          await redis.get(allowed_key) == "1" and await redis.get(denied_key) == "0" and 800 < await redis.ttl(allowed_key) <= 900)
    check("cache hit answers without GitHub", await check_repo_access_detail(TEST_USER_ID, "not-a-token", PRIVATE_INSTALLED_REPO) is Access.ALLOWED)

    await redis.delete(allowed_key)
    decision = await check_repo_access_detail(TEST_USER_ID, "ghu_revoked_or_expired_token", PRIVATE_INSTALLED_REPO)
    check("revoked GitHub token → TOKEN_INVALID, denied, not cached", decision is Access.TOKEN_INVALID and await redis.get(allowed_key) is None)

    settings = get_settings()
    real_api = settings.github_api_url
    settings.github_api_url = "http://127.0.0.1:9"  # nothing listens here: connection refused
    try:
        decision = await check_repo_access_detail(TEST_USER_ID, token, PRIVATE_INSTALLED_REPO)
    finally:
        settings.github_api_url = real_api
    check("GitHub unreachable → fail closed (denied) and not cached",
          decision is Access.UNKNOWN and await redis.get(allowed_key) is None)

    for repo in (PRIVATE_INSTALLED_REPO, PUBLIC_REPO, MISSING_REPO):
        await redis.delete(f"perm:{TEST_USER_ID}:{repo.lower()}")


async def main() -> int:
    token = await installation_token()
    await test_sessions(token)
    await test_routes(token)
    await test_permissions(token)
    for r in results:
        print(f"[{'PASS' if r.passed else 'FAIL'}] {r.name}{' — ' + r.detail if r.detail else ''}")
    passed = sum(r.passed for r in results)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
