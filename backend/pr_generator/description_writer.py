from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from github import GithubException

from core.config import get_settings
from core.exceptions import RepoNotIndexedError, VectorStoreError
from core.llm import chat
from core.logging import get_logger, repo_id_ctx
from github_app.client import GitHubClient
from pr_generator.diff_analyzer import PRDiffAnalysis, SymbolChange, analyze_pr_diff
from storage.chromadb_client import VectorStore
from storage.graph_db import GraphDB
from storage.postgres_client import PostgresClient

logger = get_logger("pr_generator.description_writer")

COMMENT_MARKER = "<!-- codeagent:pr-description -->"
_MAX_SYMBOL_CHARS = 1500
_MAX_CALLERS_PER_SYMBOL = 8

SYSTEM_PROMPT = """You write pull request descriptions for code reviewers.
Use only the facts provided: the diff analysis, the code of changed symbols, and the callers found in the code graph.
Output GitHub Markdown with exactly these four sections and nothing before or after them:

## What This PR Does
1-3 sentences on the purpose of the change, written for a reviewer.

## Changes Made
For each changed symbol: what it does now, what changed, and why it matters. Reference symbols as `file_path` `name`.

## Impact Analysis
Which other parts of the codebase call the changed symbols, using the caller list provided.
If no callers were found, say so and note what that implies (new code, entry points, or dynamic dispatch).

## Files Changed
One bullet per file: `path` — one-line description of what changed in it."""


async def collect_impact(
    store: VectorStore | None, repo_full_name: str, symbols: list[SymbolChange]
) -> dict[str, list[dict[str, Any]]]:
    """Callers of each modified/deleted symbol from the code graph, enriched with their code from ChromaDB."""
    impact: dict[str, list[dict[str, Any]]] = {}
    try:
        async with GraphDB.open(repo_full_name) as graph:
            for sym in symbols:
                callers = [c for c in await graph.callers_of_symbol(sym.symbol, limit=_MAX_CALLERS_PER_SYMBOL)
                           if c["file_path"] != sym.file_path or c["display_name"] != sym.symbol]
                impact[sym.qualified_name] = callers
    except RepoNotIndexedError:
        logger.info("repo has no code graph yet; impact analysis limited to the diff")
        return impact

    if store is not None:
        ids = [c["id"] for callers in impact.values() for c in callers]
        try:
            code = {row["chunk_id"]: row["content"] for row in await store.get_by_ids(repo_full_name, ids)}
        except RepoNotIndexedError:
            code = {}
        for callers in impact.values():
            for caller in callers:
                caller["content"] = code.get(caller["id"], "")
    return impact


def _symbol_block(label: str, sym: SymbolChange) -> str:
    parts = [f"- {label} {sym.node_type} `{sym.qualified_name}` in `{sym.file_path}` (L{sym.start_line}-L{sym.end_line})"]
    if sym.old_content is not None and sym.new_content is not None:
        parts.append(f"  Before:\n```\n{sym.old_content[:_MAX_SYMBOL_CHARS]}\n```")
        parts.append(f"  After:\n```\n{sym.new_content[:_MAX_SYMBOL_CHARS]}\n```")
    elif sym.new_content is not None:
        parts.append(f"```\n{sym.new_content[:_MAX_SYMBOL_CHARS]}\n```")
    return "\n".join(parts)


def build_prompt(analysis: PRDiffAnalysis, impact: dict[str, list[dict[str, Any]]]) -> str:
    budget = get_settings().pr_patch_char_budget
    files = "\n".join(
        f"- `{f.path}` [{f.status}{f' from {f.previous_path}' if f.previous_path else ''}] +{f.additions} -{f.deletions}"
        for f in analysis.changed_files
    )
    symbols = "\n\n".join(
        [_symbol_block("ADDED", s) for s in analysis.added_symbols]
        + [_symbol_block("MODIFIED", s) for s in analysis.modified_symbols]
        + [_symbol_block("DELETED", s) for s in analysis.deleted_symbols]
    )[:budget]
    impact_lines = []
    for name, callers in impact.items():
        if not callers:
            impact_lines.append(f"- `{name}`: no callers found in the indexed code graph")
            continue
        impact_lines.append(f"- `{name}` is called by:")
        for c in callers:
            certainty = "" if c["resolved"] else " (name match, unresolved)"
            snippet = "\n".join(c.get("content", "").splitlines()[:8])
            impact_lines.append(
                f"  - `{c['display_name']}` in `{c['file_path']}` L{c['start_line']}-L{c['end_line']}{certainty}"
                + (f"\n```\n{snippet}\n```" if snippet else "")
            )
    patches = "\n\n".join(f"--- {f.path}\n{f.patch}" for f in analysis.changed_files if f.patch)
    remaining = max(budget - len(symbols), 2000)
    return (
        f"PR title: {analysis.title}\nPR body: {analysis.body[:1000] or '(empty)'}\n"
        f"Totals: +{analysis.total_additions} -{analysis.total_deletions}\n\n"
        f"Changed files:\n{files}\n\nChanged symbols (from AST diff):\n{symbols or '(no supported-language symbols changed)'}\n\n"
        f"Callers of modified/deleted symbols (code graph):\n{chr(10).join(impact_lines) or '(none)'}\n\n"
        f"Raw patches (truncated):\n{patches[:remaining]}"
    )


async def generate_description(analysis: PRDiffAnalysis, impact: dict[str, list[dict[str, Any]]]) -> str:
    text = await chat(
        [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": build_prompt(analysis, impact)}],
        temperature=0.2,
        max_tokens=2000,
    )
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"{COMMENT_MARKER}\n{text.strip()}\n\n---\n*Generated by Codebase Intelligence Agent — {stamp}*"


async def run_pr_description(repo_full_name: str, pr_number: int, installation_id: int) -> dict[str, Any]:
    gh = GitHubClient(installation_id)
    async with PostgresClient.session() as db:
        repo = await db.get_repo_by_full_name(repo_full_name)
        if repo is None:
            raise RepoNotIndexedError(f"{repo_full_name} is not registered")
        repo_id = str(repo["id"])
        ctx_token = repo_id_ctx.set(repo_id)
        try:
            analysis = await analyze_pr_diff(gh, repo_full_name, pr_number)
            try:
                store: VectorStore | None = await VectorStore.connect()
            except VectorStoreError as exc:
                logger.warning("vector store unavailable; describing from diff and graph only", extra={"error": str(exc)})
                store = None
            impact = await collect_impact(store, repo_full_name, analysis.modified_symbols + analysis.deleted_symbols)
            description = await generate_description(analysis, impact)

            async with db.pr_comment_transaction(repo_id, pr_number) as conn:
                existing = await db.get_pr_comment(conn, repo_id, pr_number)
                comment_id = await _post_or_update(gh, repo_full_name, pr_number, description,
                                                   existing["github_comment_id"] if existing else None)
                await db.save_pr_comment(conn, repo_id, pr_number, comment_id, description)
            logger.info("pr description posted", extra={"pr": pr_number, "comment_id": comment_id,
                                                        "updated": existing is not None})
            return {"pr_number": pr_number, "comment_id": comment_id, "updated": existing is not None}
        finally:
            repo_id_ctx.reset(ctx_token)


async def _post_or_update(gh: GitHubClient, repo_full_name: str, pr_number: int, body: str,
                          comment_id: int | None) -> int:
    """Edit our previous comment on new pushes instead of stacking a new one per synchronize event."""
    def apply(g: Any) -> int:
        issue = g.get_repo(repo_full_name).get_issue(pr_number)
        if comment_id is not None:
            try:
                comment = issue.get_comment(comment_id)
                comment.edit(body)
                return comment.id
            except GithubException as exc:
                if exc.status != 404:
                    raise
        return issue.create_comment(body).id

    return await gh.run(apply)
