"""Repository browser tests: /api/github/repos and /api/github/install-url.

Run inside the backend container:  docker compose exec backend python -m tests.github_repos_test
Checks marked [live] call GitHub as the first real signed-in user found in Redis, so sign in through the
UI first. The rest replace GitHub with an httpx.MockTransport.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from typing import Any

import httpx

import github_app.user_repos as user_repos
import main
from auth.dependencies import SESSION_COOKIE
from auth.session import SESSION_PREFIX, SessionData, create_session, delete_session, get_redis, get_session
from core.config import get_settings
from storage.postgres_client import PostgresClient

INSTALLED_REPO = "Yuvraj-018/NEXUS"
FAKE_USER_ID = -5151

results: list[tuple[str, bool, str]] = []
real_async_client = httpx.AsyncClient


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))


async def real_user_session() -> tuple[str, SessionData] | None:
    async for key in get_redis().scan_iter(f"{SESSION_PREFIX}*"):
        session_id = key[len(SESSION_PREFIX):]
        session = await get_session(session_id)
        if session and session.user_id > 0 and not session.github_access_token.startswith("test-"):
            return session_id, session
    return None


def github_mock(handler: Any) -> None:
    """Every httpx client the module creates from now on talks to `handler` instead of GitHub."""
    user_repos.httpx.AsyncClient = lambda **kw: real_async_client(transport=httpx.MockTransport(handler), **kw)  # type: ignore[attr-defined]


def github_real() -> None:
    user_repos.httpx.AsyncClient = real_async_client  # type: ignore[attr-defined]


async def main_() -> int:
    db = PostgresClient(get_settings().asyncpg_dsn)
    await db.connect()
    main.app.state.db = db
    client = real_async_client(transport=httpx.ASGITransport(app=main.app), base_url="http://testserver", timeout=60)
    fake_sid = await create_session(SessionData(FAKE_USER_ID, "repo-browser-test", "", "test-token", "2026-01-01T00:00:00Z"))
    fake = {SESSION_COOKIE: fake_sid}
    try:
        # 1. Authentication.
        r1 = await client.get("/api/github/repos")
        r2 = await client.get("/api/github/install-url", params={"repo_full_name": INSTALLED_REPO})
        check("no session → 401 on /repos and /install-url", r1.status_code == 401 and r2.status_code == 401)

        # 2. Install URL.
        r = await client.get("/api/github/install-url", params={"repo_full_name": INSTALLED_REPO}, cookies=fake)
        check("install-url → https://github.com/apps/{slug}/installations/new",
              r.status_code == 200 and r.json()["url"] == "https://github.com/apps/codebase-intelligence-agent/installations/new",
              r.text[:120])
        r = await client.get("/api/github/install-url", params={"repo_full_name": "not a repo"}, cookies=fake)
        check("install-url rejects a malformed name (422)", r.status_code == 422)

        # 3. Pagination follows Link: rel="next" and stops at the cap.
        calls: list[str] = []

        def paged(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            page = int(request.url.params.get("page", 1))
            items = [{"id": page * 1000 + i} for i in range(100)]
            headers = {"Link": f'<https://api.github.com/user/repos?per_page=100&page={page + 1}>; rel="next"'} if page < 3 else {}
            return httpx.Response(200, json=items, headers=headers)

        async with real_async_client(transport=httpx.MockTransport(paged)) as mock:
            items, truncated = await user_repos._paginate(mock, "https://api.github.com/user/repos", {}, {"per_page": 100})
            check("pagination: 3 pages followed via Link header, all 300 items, not truncated",
                  len(items) == 300 and not truncated and len(calls) == 3, f"{len(items)} items, {len(calls)} requests")
            calls.clear()
            items, truncated = await user_repos._paginate(mock, "https://api.github.com/user/repos", {}, {"per_page": 100}, limit=250)
            check("pagination: cap stops early and reports truncation", len(items) == 250 and truncated and len(calls) == 3)

        # 4. GitHub 401 → 401, and nothing cached.
        await user_repos.invalidate_user_repos(FAKE_USER_ID)
        github_mock(lambda _: httpx.Response(401, json={"message": "Bad credentials"}))
        r = await client.get("/api/github/repos", cookies=fake)
        github_real()
        check("GitHub 401 → 401 sign-in-again", r.status_code == 401 and "sign in again" in r.text,
              f"{r.status_code} {r.text[:80]}")

        # 5. Rate limit: 429 with Retry-After when nothing is cached, the stale copy when something is.
        reset = int(time.time()) + 120
        github_mock(lambda _: httpx.Response(403, json={"message": "API rate limit exceeded"},
                                             headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)}))
        r = await client.get("/api/github/repos", cookies=fake)
        retry_after = int(r.headers.get("retry-after", 0))
        check("rate limited, no cache → 429 with Retry-After from X-RateLimit-Reset",
              r.status_code == 429 and 110 <= retry_after <= 121, f"{r.status_code} retry-after={retry_after}")
        stale = {"fetched_at": time.time() - 900, "truncated": False, "installed": {},
                 "repos": [{"full_name": "someone/old", "name": "old", "owner": "someone", "private": False,
                            "language": None, "description": None, "updated_at": None,
                            "html_url": "https://github.com/someone/old", "default_branch": "main"}]}
        await get_redis().set(user_repos.cache_key(FAKE_USER_ID), json.dumps(stale), ex=60)
        r = await client.get("/api/github/repos", cookies=fake)
        github_real()
        check("rate limited, stale cache → 200 with the stale copy",
              r.status_code == 200 and r.json()["source"] == "stale" and r.json()["available"][0]["full_name"] == "someone/old")
        await user_repos.invalidate_user_repos(FAKE_USER_ID)

        live = await real_user_session()
        if live is None:
            check("[live] a real signed-in session exists (sign in through the UI)", False)
        else:
            session_id, user = live
            cookies = {SESSION_COOKIE: session_id}

            # 6. Cache: two rapid opens make one GitHub fetch.
            await user_repos.invalidate_user_repos(user.user_id)
            fetches = 0
            real_fetch = user_repos._fetch_from_github

            async def counting_fetch(u: SessionData) -> dict[str, Any]:
                nonlocal fetches
                fetches += 1
                return await real_fetch(u)

            user_repos._fetch_from_github = counting_fetch  # type: ignore[assignment]
            started = time.perf_counter()
            first = await client.get("/api/github/repos", cookies=cookies)
            cold_ms = (time.perf_counter() - started) * 1000
            started = time.perf_counter()
            second = await client.get("/api/github/repos", cookies=cookies)
            warm_ms = (time.perf_counter() - started) * 1000
            fetches_after_two_opens = fetches
            refreshed = await client.get("/api/github/repos", params={"refresh": "true"}, cookies=cookies)
            user_repos._fetch_from_github = real_fetch  # type: ignore[assignment]
            check("[live] two rapid opens → one GitHub fetch, second served from cache",
                  first.status_code == 200 and second.json()["source"] == "cache" and fetches_after_two_opens == 1,
                  f"cold {cold_ms:.0f} ms, cached {warm_ms:.0f} ms")
            check("[live] refresh=true bypasses the cache", refreshed.json()["source"] == "github" and fetches == 2)

            # 7. Shape: installed vs available, joined with index status.
            body = first.json()
            installed = {r["full_name"]: r for r in body["installed"]}
            available = {r["full_name"] for r in body["available"]}
            nexus = installed.get(INSTALLED_REPO, {})
            check("[live] installed repo listed with installation id and index status",
                  bool(nexus.get("installation_id")) and nexus.get("indexed") is True and nexus.get("repo_id"),
                  f"{len(installed)} installed, {len(available)} available")
            check("[live] no repo in both lists; available repos have no installation id",
                  not (set(installed) & available) and all(r["installation_id"] is None for r in body["available"]))
            fields = {"full_name", "name", "owner", "private", "language", "updated_at", "indexed", "index_status"}
            check("[live] every repo carries the card fields",
                  all(fields <= r.keys() for r in body["installed"] + body["available"]))

            # 8. Queuing an index invalidates the cache.
            queued: list[tuple[str, str]] = []
            real_task = main.index_repo_task
            main.index_repo_task = type("Stub", (), {"delay": staticmethod(lambda *a: queued.append(a))})  # type: ignore[assignment]
            r = await client.post("/api/repos/index", json={"repo_full_name": INSTALLED_REPO}, cookies=cookies)
            main.index_repo_task = real_task  # type: ignore[assignment]
            cached_after = await get_redis().exists(user_repos.cache_key(user.user_id))
            for _, job_id in queued:
                await db.fail_job(job_id, "test job: never run (github_repos_test)")
            check("[live] POST /api/repos/index invalidates user_repos:{user_id}",
                  r.status_code == 202 and len(queued) == 1 and cached_after == 0, f"{r.status_code}")
    finally:
        github_real()
        await delete_session(fake_sid)
        await user_repos.invalidate_user_repos(FAKE_USER_ID)
        await client.aclose()
        await db.close()

    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}{' — ' + detail if detail else ''}")
    passed = sum(ok for _, ok, _ in results)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main_()))
