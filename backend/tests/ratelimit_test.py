"""Rate limiter tests: the Lua bucket directly (with a fake clock) and the live API.

Run inside the backend container:  docker compose exec backend python -m tests.ratelimit_test
The HTTP part queries a repo the test identity cannot read: each request passes the limiter (spending a
token) and then gets 403, so the limiter is exercised end to end without spending any LLM quota.
"""
from __future__ import annotations

import asyncio
import sys
import time

import httpx

from auth.session import SESSION_PREFIX, SessionData, create_session, get_redis
from core.config import get_settings
from ratelimit.token_bucket import KEY_PREFIX, TokenBucket
from tests.auth_test import installation_token

BASE_URL = "http://localhost:8090"
UNREADABLE_REPO = "Yuvraj-018/this-repo-does-not-exist-7f3a"
UNIT_USER, USER_A, USER_B = -9001, -9101, -9102

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))


class FakeClock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


async def unit_tests() -> None:
    redis = get_redis()
    s = get_settings()
    clock = FakeClock()
    bucket = TokenBucket(redis, s.rate_limit_capacity, s.rate_limit_refill_per_second, clock=clock)
    await redis.delete(f"{KEY_PREFIX}{UNIT_USER}")

    burst = [await bucket.consume(UNIT_USER) for _ in range(8)]
    check("bucket: 8 requests in a burst all allowed", all(ok for ok, _ in burst))
    ok, retry = await bucket.consume(UNIT_USER)
    check("bucket: 9th request rejected with retry_after > 0", not ok and retry > 0, f"retry_after={retry}s")
    clock.now += 20
    ok, _ = await bucket.consume(UNIT_USER)
    check("bucket: after 20 s one token has refilled", ok)
    ok, retry = await bucket.consume(UNIT_USER)
    check("bucket: and only one", not ok and retry == 20, f"retry_after={retry}s")
    clock.now += 3600
    allowed = sum([(await bucket.consume(UNIT_USER))[0] for _ in range(12)])
    check("bucket: long idle refills to capacity, never beyond", allowed == 8, f"{allowed} allowed of 12")

    await redis.delete(f"{KEY_PREFIX}{UNIT_USER}")
    outcomes = await asyncio.gather(*(bucket.consume(UNIT_USER) for _ in range(20)))
    passed = sum(ok for ok, _ in outcomes)
    check("bucket: 20 concurrent requests on a full bucket → exactly 8 pass (atomic)", passed == 8, f"{passed} passed")
    await redis.delete(f"{KEY_PREFIX}{UNIT_USER}")


async def http_tests() -> None:
    redis = get_redis()
    token = await installation_token()
    sessions = {
        user: await create_session(SessionData(user, f"ratelimit-{abs(user)}", "", token, "2026-01-01T00:00:00+00:00"))
        for user in (USER_A, USER_B)
    }
    for user in (USER_A, USER_B):
        await redis.delete(f"{KEY_PREFIX}{user}")
    body = {"repo_full_name": UNREADABLE_REPO, "query": "rate limit probe"}

    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as client:
        r = await client.post("/api/query", json=body)
        check("unauthenticated → 401, not 429", r.status_code == 401)

        a = {"session_id": sessions[USER_A]}
        codes = [(await client.post("/api/query", json=body, cookies=a)).status_code for _ in range(8)]
        check("user A: 8 rapid queries all pass the limiter", all(c != 429 for c in codes), f"statuses {sorted(set(codes))}")

        r = await client.post("/api/query", json=body, cookies=a)
        detail = r.json().get("detail", {}) if r.status_code == 429 else {}
        check("user A: 9th query → 429 with Retry-After header and JSON body",
              r.status_code == 429 and int(r.headers.get("retry-after", 0)) > 0 and detail.get("retry_after_seconds", 0) > 0,
              f"status {r.status_code}, Retry-After {r.headers.get('retry-after')}, body {detail}")

        r = await client.post("/api/query/stream", json=body, cookies=a)
        check("user A: the streaming endpoint shares the same bucket → 429", r.status_code == 429)

        r = await client.post("/api/query", json=body, cookies={"session_id": sessions[USER_B]})
        check("user B is unaffected by user A's empty bucket", r.status_code != 429, f"status {r.status_code}")

        health = [(await client.get("/api/health")).status_code for _ in range(20)]
        check("/api/health is never rate limited (20 rapid calls)", 429 not in health)

        # Simulate 20 s passing for user A by moving the bucket's last refill back.
        key = f"{KEY_PREFIX}{USER_A}"
        await redis.hset(key, "last_refill", float(await redis.hget(key, "last_refill")) - 20)
        r = await client.post("/api/query", json=body, cookies=a)
        check("user A: after 20 s, the next query passes again", r.status_code != 429, f"status {r.status_code}")

    for user, sid in sessions.items():
        await redis.delete(f"{KEY_PREFIX}{user}", f"{SESSION_PREFIX}{sid}", f"perm:{user}:{UNREADABLE_REPO.lower()}")


async def main() -> int:
    await unit_tests()
    await http_tests()
    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}{' — ' + detail if detail else ''}")
    passed = sum(ok for _, ok, _ in results)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
