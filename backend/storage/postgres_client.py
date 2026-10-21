from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from core.config import get_settings
from core.exceptions import DatabaseError, RepoNotFoundError
from core.logging import get_logger

logger = get_logger("storage.postgres")


class PostgresClient:
    """Thin async repository over asyncpg. One pool per event loop (API process or Celery task)."""

    def __init__(self, dsn: str, min_size: int = 1, max_size: int = 10) -> None:
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._pool: asyncpg.Pool | None = None

    @classmethod
    @asynccontextmanager
    async def session(cls, max_size: int = 4) -> AsyncIterator[PostgresClient]:
        client = cls(get_settings().asyncpg_dsn, max_size=max_size)
        await client.connect()
        try:
            yield client
        finally:
            await client.close()

    async def connect(self) -> None:
        try:
            self._pool = await asyncpg.create_pool(self._dsn, min_size=self._min_size, max_size=self._max_size)
        except (OSError, asyncpg.PostgresError) as exc:
            logger.error("postgres connection failed", extra={"error": str(exc)})
            raise DatabaseError(f"cannot connect to postgres: {exc}") from exc

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise DatabaseError("postgres pool not initialised")
        return self._pool

    async def _fetch(self, sql: str, *args: Any) -> list[asyncpg.Record]:
        try:
            return await self.pool.fetch(sql, *args)
        except (OSError, asyncpg.PostgresError) as exc:
            raise DatabaseError(str(exc)) from exc

    async def _fetchrow(self, sql: str, *args: Any) -> asyncpg.Record | None:
        try:
            return await self.pool.fetchrow(sql, *args)
        except (OSError, asyncpg.PostgresError) as exc:
            raise DatabaseError(str(exc)) from exc

    async def _execute(self, sql: str, *args: Any) -> str:
        try:
            return await self.pool.execute(sql, *args)
        except (OSError, asyncpg.PostgresError) as exc:
            raise DatabaseError(str(exc)) from exc

    async def ping(self) -> None:
        await self._fetchrow("SELECT 1")

    # ---- repos -----------------------------------------------------------------

    async def upsert_repo(
        self,
        github_repo_id: int,
        full_name: str,
        installation_id: int | None,
        default_branch: str | None = None,
    ) -> dict[str, Any]:
        owner, name = full_name.split("/", 1)
        row = await self._fetchrow(
            """
            INSERT INTO repos (github_repo_id, owner, name, full_name, installation_id, default_branch)
            VALUES ($1, $2, $3, $4, $5, COALESCE($6, 'main'))
            ON CONFLICT (github_repo_id) DO UPDATE SET
                owner = EXCLUDED.owner,
                name = EXCLUDED.name,
                full_name = EXCLUDED.full_name,
                installation_id = COALESCE(EXCLUDED.installation_id, repos.installation_id),
                default_branch = COALESCE($6, repos.default_branch),
                updated_at = NOW()
            RETURNING *
            """,
            github_repo_id, owner, name, full_name, installation_id, default_branch,
        )
        assert row is not None
        return dict(row)

    async def get_repo(self, repo_id: str) -> dict[str, Any]:
        row = await self._fetchrow("SELECT * FROM repos WHERE id = $1::uuid", repo_id)
        if row is None:
            raise RepoNotFoundError(f"repo {repo_id} not registered")
        return dict(row)

    async def get_repo_by_full_name(self, full_name: str) -> dict[str, Any] | None:
        row = await self._fetchrow("SELECT * FROM repos WHERE lower(full_name) = lower($1)", full_name)
        return dict(row) if row else None

    async def list_repos(self) -> list[dict[str, Any]]:
        return [dict(r) for r in await self._fetch("SELECT * FROM repos ORDER BY full_name")]

    async def set_repo_status(self, repo_id: str, status: str) -> None:
        await self._execute(
            "UPDATE repos SET index_status = $2, updated_at = NOW() WHERE id = $1::uuid", repo_id, status
        )

    async def set_default_branch(self, repo_id: str, branch: str) -> None:
        await self._execute(
            "UPDATE repos SET default_branch = $2, updated_at = NOW() WHERE id = $1::uuid", repo_id, branch
        )

    async def mark_repo_indexed(self, repo_id: str, chunk_count: int) -> None:
        await self._execute(
            """
            UPDATE repos SET index_status = 'complete', indexed_at = NOW(),
                   chunk_count = $2, updated_at = NOW()
            WHERE id = $1::uuid
            """,
            repo_id, chunk_count,
        )

    async def delete_repos(self, github_repo_ids: list[int], installation_id: int | None = None) -> list[tuple[str, str]]:
        """Delete repos (cascading to jobs, PR comments and query history); returns (repo_id, full_name) pairs.

        With installation_id, every repo of that installation goes, for uninstalls whose payload omits the list.
        """
        rows = await self._fetch(
            """
            DELETE FROM repos
            WHERE github_repo_id = ANY($1::bigint[]) OR ($2::bigint IS NOT NULL AND installation_id = $2)
            RETURNING id, full_name
            """,
            github_repo_ids, installation_id,
        )
        return [(str(r["id"]), r["full_name"]) for r in rows]

    # ---- indexing jobs ---------------------------------------------------------

    async def create_job(self, repo_id: str, triggered_by: str, commit_sha: str | None = None) -> str:
        row = await self._fetchrow(
            "INSERT INTO indexing_jobs (repo_id, triggered_by, commit_sha) VALUES ($1::uuid, $2, $3) RETURNING id",
            repo_id, triggered_by, commit_sha,
        )
        assert row is not None
        return str(row["id"])

    async def start_job(self, job_id: str) -> None:
        await self._execute(
            "UPDATE indexing_jobs SET status = 'running', started_at = NOW() WHERE id = $1::uuid", job_id
        )

    async def complete_job(self, job_id: str, commit_sha: str) -> None:
        await self._execute(
            """
            UPDATE indexing_jobs SET status = 'complete', commit_sha = $2, completed_at = NOW()
            WHERE id = $1::uuid
            """,
            job_id, commit_sha,
        )

    async def fail_job(self, job_id: str, error_message: str) -> None:
        await self._execute(
            """
            UPDATE indexing_jobs SET status = 'failed', error_message = $2, completed_at = NOW()
            WHERE id = $1::uuid
            """,
            job_id, error_message[:4000],
        )

    async def list_jobs(self, repo_id: str, limit: int = 20) -> list[dict[str, Any]]:
        rows = await self._fetch(
            "SELECT * FROM indexing_jobs WHERE repo_id = $1::uuid ORDER BY created_at DESC LIMIT $2",
            repo_id, limit,
        )
        return [dict(r) for r in rows]

    async def latest_indexed_commit(self, repo_id: str) -> str | None:
        row = await self._fetchrow(
            """
            SELECT commit_sha FROM indexing_jobs
            WHERE repo_id = $1::uuid AND status = 'complete'
            ORDER BY completed_at DESC LIMIT 1
            """,
            repo_id,
        )
        return row["commit_sha"] if row else None

    async def fail_stale_jobs(self, older_than_minutes: int) -> list[str]:
        """Jobs left 'running' by a crashed worker are failed so the repo can be re-indexed."""
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                rows = await conn.fetch(
                    """
                    UPDATE indexing_jobs
                    SET status = 'failed', completed_at = NOW(),
                        error_message = 'worker died: job exceeded stale timeout while running'
                    WHERE status = 'running' AND started_at < NOW() - make_interval(mins => $1)
                    RETURNING id, repo_id
                    """,
                    older_than_minutes,
                )
                repo_ids = list({r["repo_id"] for r in rows})
                if repo_ids:
                    await conn.execute(
                        """
                        UPDATE repos SET index_status = 'failed', updated_at = NOW()
                        WHERE id = ANY($1::uuid[]) AND index_status = 'indexing'
                        """,
                        repo_ids,
                    )
                return [str(r["id"]) for r in rows]
        except (OSError, asyncpg.PostgresError) as exc:
            raise DatabaseError(str(exc)) from exc

    @asynccontextmanager
    async def repo_lock(self, repo_id: str) -> AsyncIterator[None]:
        """Session-level advisory lock: serialises concurrent indexing runs of the same repo."""
        try:
            async with self.pool.acquire() as conn:
                await conn.execute("SELECT pg_advisory_lock(hashtext($1))", f"index:{repo_id}")
                try:
                    yield
                finally:
                    await conn.execute("SELECT pg_advisory_unlock(hashtext($1))", f"index:{repo_id}")
        except (OSError, asyncpg.PostgresError) as exc:
            raise DatabaseError(str(exc)) from exc

    # ---- PR comments -----------------------------------------------------------

    @asynccontextmanager
    async def pr_comment_transaction(self, repo_id: str, pr_number: int) -> AsyncIterator[asyncpg.Connection]:
        """Transaction holding an advisory lock per PR so concurrent webhook deliveries never double-post."""
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"pr:{repo_id}:{pr_number}")
                yield conn
        except (OSError, asyncpg.PostgresError) as exc:
            raise DatabaseError(str(exc)) from exc

    @staticmethod
    async def get_pr_comment(conn: asyncpg.Connection, repo_id: str, pr_number: int) -> dict[str, Any] | None:
        row = await conn.fetchrow(
            "SELECT * FROM pr_comments WHERE repo_id = $1::uuid AND pr_number = $2", repo_id, pr_number
        )
        return dict(row) if row else None

    @staticmethod
    async def save_pr_comment(
        conn: asyncpg.Connection, repo_id: str, pr_number: int, comment_id: int, text: str
    ) -> None:
        await conn.execute(
            """
            INSERT INTO pr_comments (repo_id, pr_number, github_comment_id, description_text)
            VALUES ($1::uuid, $2, $3, $4)
            ON CONFLICT (repo_id, pr_number) DO UPDATE SET
                github_comment_id = EXCLUDED.github_comment_id,
                description_text = EXCLUDED.description_text
            """,
            repo_id, pr_number, comment_id, text,
        )

    # ---- query history ---------------------------------------------------------

    async def record_query(
        self, repo_id: str, query: str, answer: str, sources: list[dict[str, Any]], latency_ms: int
    ) -> None:
        await self._execute(
            """
            INSERT INTO query_history (repo_id, query, answer, sources, latency_ms)
            VALUES ($1::uuid, $2, $3, $4::jsonb, $5)
            """,
            repo_id, query, answer, json.dumps(sources), latency_ms,
        )
