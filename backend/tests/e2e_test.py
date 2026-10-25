"""End-to-end check against a running stack.

Run inside the backend container:  docker compose exec backend python -m tests.e2e_test
Authenticates with a server-side session built from E2E_GITHUB_TOKEN, or an App installation token.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from dataclasses import dataclass

import httpx

from auth.session import SessionData, create_session, delete_session
from core.config import get_settings
from github_app.auth import _app_headers, get_installation_token
from pr_generator.description_writer import generate_description
from pr_generator.diff_analyzer import FileChange, PRDiffAnalysis, diff_symbols

BASE_URL = os.environ.get("E2E_BASE_URL", "http://localhost:8090")
REPO = os.environ.get("E2E_REPO", "psf/requests")
INDEX_TIMEOUT_S = 600
QUERY_TIMEOUT_S = 30
# Groq's free tier allows ~8k tokens/minute per model; pausing between queries measures per-query
# latency instead of queueing behind the previous query's rate-limit window.
QUERY_PAUSE_S = float(os.environ.get("E2E_QUERY_PAUSE_S", "0"))

QUERIES = [
    "What does the `prepare_body` method do?",
    "Walk me through what happens when requests.get() is called.",
    "How are redirects handled?",
    "How is authentication structured in this codebase?",
    "How does a Session merge its settings with per-request settings?",
]

OLD_SRC = '''def fetch(url, retries=1):
    """Fetch a URL."""
    return http_get(url)
'''
NEW_SRC = '''def fetch(url, retries=3, timeout=10):
    """Fetch a URL, retrying transient failures."""
    for attempt in range(retries):
        try:
            return http_get(url, timeout=timeout)
        except TimeoutError:
            backoff(attempt)
    raise FetchError(url)


def backoff(attempt):
    time.sleep(2 ** attempt)
'''


async def e2e_session() -> str:
    """A real Redis session for a test identity; the API authorizes it against GitHub like any user."""
    token = os.environ.get("E2E_GITHUB_TOKEN")
    if not token:
        async with httpx.AsyncClient(timeout=20) as client:
            installations = (await client.get(f"{get_settings().github_api_url}/app/installations", headers=_app_headers())).json()
        token = await get_installation_token(installations[0]["id"])
    return await create_session(SessionData(-1, "e2e-test", "", token, "1970-01-01T00:00:00+00:00"))


@dataclass
class Result:
    name: str
    passed: bool
    detail: str


async def wait_for_index(client: httpx.AsyncClient) -> Result:
    response = await client.post("/api/repos/index", json={"repo_full_name": REPO})
    if response.status_code != 202:
        return Result("index", False, f"trigger returned {response.status_code}: {response.text}")
    repo_id, job_id = response.json()["repo_id"], response.json()["job_id"]
    deadline = time.monotonic() + INDEX_TIMEOUT_S
    while time.monotonic() < deadline:
        status = (await client.get(f"/api/repos/{repo_id}/status")).json()
        job = next((j for j in status["jobs"] if j["id"] == job_id), None)
        if job and job["status"] == "complete":
            return Result("index", True, f"{status['repo']['chunk_count']} chunks, graph={status['graph']}")
        if job and job["status"] == "failed":
            return Result("index", False, job["error_message"] or "failed")
        await asyncio.sleep(5)
    return Result("index", False, f"not complete after {INDEX_TIMEOUT_S}s")


async def run_query(client: httpx.AsyncClient, query: str) -> Result:
    started = time.perf_counter()
    response = await client.post("/api/query", json={"repo_full_name": REPO, "query": query})
    elapsed = time.perf_counter() - started
    if response.status_code != 200:
        return Result(query, False, f"HTTP {response.status_code}: {response.text[:200]}")
    body = response.json()
    problems = []
    if not body["final_answer"].strip():
        problems.append("empty answer")
    if not body["citations"]:
        problems.append("no citations")
    if elapsed > QUERY_TIMEOUT_S:
        problems.append(f"took {elapsed:.1f}s")
    detail = "; ".join(problems) or f"{elapsed:.1f}s, {len(body['citations'])} citations, intent={body['intent']}"
    return Result(query, not problems, detail)


async def pr_description() -> Result:
    added, modified, deleted = diff_symbols("e2e/test", "net.py", OLD_SRC, NEW_SRC)
    analysis = PRDiffAnalysis(
        title="Retry transient fetch failures", body="", head_sha="e2e",
        added_symbols=added, modified_symbols=modified, deleted_symbols=deleted,
        changed_files=[FileChange("net.py", "modified", 10, 2, None)], total_additions=10, total_deletions=2,
    )
    if [s.symbol for s in added] != ["backoff"] or [s.symbol for s in modified] != ["fetch"]:
        return Result("pr_description", False, f"diff wrong: added={added}, modified={modified}")
    text = await generate_description(analysis, {"fetch": []})
    sections = ["## What This PR Does", "## Changes Made", "## Impact Analysis", "## Files Changed"]
    missing = [s for s in sections if s not in text]
    return Result("pr_description", not missing, f"missing {missing}" if missing else f"{len(text)} chars")


async def main() -> int:
    results: list[Result] = []
    session_id = await e2e_session()
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=120.0, cookies={"session_id": session_id}) as client:
        health = await client.get("/api/health")
        results.append(Result("health", health.status_code == 200, health.text[:300]))
        index = await wait_for_index(client)
        results.append(index)
        if index.passed:
            for i, q in enumerate(QUERIES):
                if i and QUERY_PAUSE_S:
                    await asyncio.sleep(QUERY_PAUSE_S)
                results.append(await run_query(client, q))
    results.append(await pr_description())
    await delete_session(session_id)

    for r in results:
        print(f"[{'PASS' if r.passed else 'FAIL'}] {r.name}: {r.detail}")
    passed = sum(r.passed for r in results)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
