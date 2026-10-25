from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

from core.config import get_settings
from core.exceptions import GraphStoreError, RepoNotIndexedError
from indexing.cloner import repo_root

SCHEMA = """
CREATE TABLE IF NOT EXISTS symbols (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    display_name TEXT NOT NULL,
    node_type TEXT NOT NULL,
    file_path TEXT NOT NULL,
    start_line INTEGER,
    end_line INTEGER,
    parent_class TEXT
);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols (name);

CREATE TABLE IF NOT EXISTS call_edges (
    caller_id TEXT REFERENCES symbols(id),
    callee_name TEXT NOT NULL,
    callee_id TEXT,
    is_member INTEGER NOT NULL DEFAULT 0,  -- 1 when only ever called through a receiver (obj.name())
    PRIMARY KEY (caller_id, callee_name)
);
CREATE INDEX IF NOT EXISTS idx_call_edges_callee ON call_edges (callee_id);
CREATE INDEX IF NOT EXISTS idx_call_edges_callee_name ON call_edges (callee_name);

CREATE TABLE IF NOT EXISTS import_edges (
    importer_file TEXT NOT NULL,
    imported_module TEXT NOT NULL,
    imported_symbols TEXT,
    PRIMARY KEY (importer_file, imported_module)
);
"""

_SYMBOL_COLUMNS = "id, name, display_name, node_type, file_path, start_line, end_line, parent_class"


def graph_path(repo_full_name: str) -> Path:
    owner, name = repo_full_name.split("/", 1)
    return repo_root(owner, name) / get_settings().graph_db_filename


def _placeholders(n: int) -> str:
    return ",".join("?" * n)


class GraphDB:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    @classmethod
    @asynccontextmanager
    async def open(cls, repo_full_name: str, create: bool = False) -> AsyncIterator[GraphDB]:
        path = graph_path(repo_full_name)
        if not create and not path.exists():
            raise RepoNotIndexedError(f"no code graph for {repo_full_name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            conn = await aiosqlite.connect(path)
        except sqlite3.Error as exc:
            raise GraphStoreError(f"cannot open graph db {path}: {exc}") from exc
        conn.row_factory = aiosqlite.Row
        try:
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.executescript(SCHEMA)
            yield cls(conn)
        except sqlite3.Error as exc:
            raise GraphStoreError(f"graph db error for {repo_full_name}: {exc}") from exc
        finally:
            await conn.close()

    async def replace_all(
        self,
        symbols: Iterable[tuple[Any, ...]],
        call_edges: Iterable[tuple[str, str, int]],
        import_edges: Iterable[tuple[str, str, str]],
    ) -> None:
        """Atomically swap the whole graph: readers see either the old or the new index, never a mix."""
        try:
            await self._conn.execute("BEGIN")
            await self._conn.execute("DELETE FROM call_edges")
            await self._conn.execute("DELETE FROM import_edges")
            await self._conn.execute("DELETE FROM symbols")
            await self._conn.executemany(f"INSERT INTO symbols ({_SYMBOL_COLUMNS}) VALUES (?,?,?,?,?,?,?,?)", symbols)
            await self._conn.executemany(
                "INSERT OR IGNORE INTO call_edges (caller_id, callee_name, is_member) VALUES (?, ?, ?)", call_edges
            )
            await self._conn.executemany(
                "INSERT OR REPLACE INTO import_edges (importer_file, imported_module, imported_symbols) VALUES (?,?,?)",
                import_edges,
            )
            await self._conn.commit()
        except sqlite3.Error as exc:
            await self._conn.rollback()
            raise GraphStoreError(f"graph write failed: {exc}") from exc

    async def all_symbols(self) -> list[dict[str, Any]]:
        async with self._conn.execute(f"SELECT {_SYMBOL_COLUMNS} FROM symbols") as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def all_call_edges(self) -> list[dict[str, Any]]:
        async with self._conn.execute(
            "SELECT e.caller_id, e.callee_name, e.is_member, s.file_path AS caller_file FROM call_edges e "
            "JOIN symbols s ON s.id = e.caller_id"
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def all_import_edges(self) -> list[dict[str, Any]]:
        async with self._conn.execute("SELECT importer_file, imported_module, imported_symbols FROM import_edges") as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def set_callee_ids(self, resolutions: list[tuple[str, str, str]]) -> None:
        """resolutions: (callee_id, caller_id, callee_name)."""
        try:
            await self._conn.executemany(
                "UPDATE call_edges SET callee_id = ? WHERE caller_id = ? AND callee_name = ?", resolutions
            )
            await self._conn.commit()
        except sqlite3.Error as exc:
            raise GraphStoreError(f"call edge resolution write failed: {exc}") from exc

    async def neighbours(self, ids: list[str]) -> list[tuple[str, str, str]]:
        """One-hop call-graph neighbours as (origin_id, neighbour_id, relation): what `ids` call, and who calls them."""
        if not ids:
            return []
        marks = _placeholders(len(ids))
        async with self._conn.execute(
            f"""
            SELECT caller_id AS origin, callee_id AS neighbour, 'callee' AS relation FROM call_edges
            WHERE callee_id IS NOT NULL AND caller_id IN ({marks})
            UNION
            SELECT callee_id, caller_id, 'caller' FROM call_edges WHERE callee_id IN ({marks})
            """,
            ids + ids,
        ) as cur:
            return [(r["origin"], r["neighbour"], r["relation"]) for r in await cur.fetchall()]

    async def callers_of_symbol(self, name: str, limit: int = 25) -> list[dict[str, Any]]:
        """Resolved callers plus unresolved call sites that use the same name (possible callers)."""
        async with self._conn.execute(
            f"""
            SELECT DISTINCT s.id, s.display_name, s.node_type, s.file_path, s.start_line, s.end_line,
                   s.parent_class, (e.callee_id IS NOT NULL) AS resolved
            FROM call_edges e JOIN symbols s ON s.id = e.caller_id
            WHERE e.callee_id IN (SELECT id FROM symbols WHERE name = ?)
               OR (e.callee_id IS NULL AND e.callee_name = ?)
            ORDER BY resolved DESC, s.file_path
            LIMIT ?
            """,
            (name, name, limit),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def symbols_per_file(self) -> dict[str, int]:
        async with self._conn.execute("SELECT file_path, COUNT(*) AS n FROM symbols GROUP BY file_path") as cur:
            return {r["file_path"]: int(r["n"]) for r in await cur.fetchall()}

    async def resolved_calls_per_file_pair(self) -> list[tuple[str, str, int]]:
        """(caller_file, callee_file, number of resolved call edges) across the whole repo."""
        async with self._conn.execute(
            """
            SELECT caller.file_path AS caller_file, callee.file_path AS callee_file, COUNT(*) AS n
            FROM call_edges e
            JOIN symbols caller ON caller.id = e.caller_id
            JOIN symbols callee ON callee.id = e.callee_id
            GROUP BY caller.file_path, callee.file_path
            """
        ) as cur:
            return [(r["caller_file"], r["callee_file"], int(r["n"])) for r in await cur.fetchall()]

    async def counts(self) -> dict[str, int]:
        result = {}
        for table in ("symbols", "call_edges", "import_edges"):
            async with self._conn.execute(f"SELECT COUNT(*) FROM {table}") as cur:
                row = await cur.fetchone()
                result[table] = int(row[0]) if row else 0
        async with self._conn.execute("SELECT COUNT(*) FROM call_edges WHERE callee_id IS NOT NULL") as cur:
            row = await cur.fetchone()
            result["resolved_call_edges"] = int(row[0]) if row else 0
        return result
