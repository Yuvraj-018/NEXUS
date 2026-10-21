from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any

from github import Github, GithubException

from core.config import get_settings
from core.exceptions import ParseError
from core.logging import get_logger
from github_app.client import GitHubClient
from indexing.ast_parser import spec_for_path
from indexing.chunker import CodeChunk, extract_chunks

logger = get_logger("pr_generator.diff_analyzer")


@dataclass
class SymbolChange:
    file_path: str
    symbol: str
    node_type: str
    parent_class: str | None
    start_line: int
    end_line: int
    old_content: str | None
    new_content: str | None

    @property
    def qualified_name(self) -> str:
        return f"{self.parent_class}.{self.symbol}" if self.parent_class else self.symbol


@dataclass
class FileChange:
    path: str
    status: str
    additions: int
    deletions: int
    patch: str | None
    previous_path: str | None = None


@dataclass
class PRDiffAnalysis:
    title: str
    body: str
    head_sha: str
    added_symbols: list[SymbolChange] = field(default_factory=list)
    modified_symbols: list[SymbolChange] = field(default_factory=list)
    deleted_symbols: list[SymbolChange] = field(default_factory=list)
    changed_files: list[FileChange] = field(default_factory=list)
    total_additions: int = 0
    total_deletions: int = 0


SymbolKey = tuple[str, str | None, str]

_MEMBER_POINTER = re.compile(r"^[ \t]*\.\.\. \S+ \(L\d+-L\d+\)\n?", re.MULTILINE)


def _symbol_map(repo_full_name: str, path: str, source: str | None) -> dict[SymbolKey, list[CodeChunk]]:
    spec = spec_for_path(path)
    if source is None or spec is None:
        return {}
    grouped: dict[SymbolKey, list[CodeChunk]] = {}
    for chunk in extract_chunks(repo_full_name, path, source, spec).chunks:
        # Parts of a split function regroup under their symbol so a split never reads as add/delete.
        grouped.setdefault((chunk.node_type, chunk.parent_class, chunk.symbol), []).append(chunk)
    return grouped


def diff_symbols(
    repo_full_name: str, path: str, old_source: str | None, new_source: str | None, old_path: str | None = None
) -> tuple[list[SymbolChange], list[SymbolChange], list[SymbolChange]]:
    """Compare the semantic units of two versions of a file: (added, modified, deleted)."""
    old = _symbol_map(repo_full_name, old_path or path, old_source)
    new = _symbol_map(repo_full_name, path, new_source)

    def text(chunks: list[CodeChunk]) -> str:
        return "\n".join(c.content for c in chunks)

    def change(key: SymbolKey, old_chunks: list[CodeChunk] | None, new_chunks: list[CodeChunk] | None) -> SymbolChange:
        ref = new_chunks or old_chunks or []
        return SymbolChange(
            file_path=path, symbol=key[2], node_type=key[0], parent_class=key[1],
            start_line=min(c.start_line for c in ref), end_line=max(c.end_line for c in ref),
            old_content=text(old_chunks) if old_chunks else None,
            new_content=text(new_chunks) if new_chunks else None,
        )

    def semantic(chunks: list[CodeChunk]) -> str:
        # Class skeletons list their members as "... name (Lx-Ly)" pointers; adding or moving a method
        # changes those lines without changing the class, and the method is reported on its own.
        return _MEMBER_POINTER.sub("", text(chunks))

    added = [change(k, None, v) for k, v in new.items() if k not in old]
    deleted = [change(k, v, None) for k, v in old.items() if k not in new]
    modified = [change(k, old[k], v) for k, v in new.items() if k in old and semantic(old[k]) != semantic(v)]
    return added, modified, deleted


def _read(repo: Any, path: str, ref: str) -> str | None:
    try:
        content = repo.get_contents(path, ref=ref)
        if isinstance(content, list) or content.encoding != "base64":
            return None  # directory, or a file over the 1MB contents-API limit
        return content.decoded_content.decode("utf-8")
    except GithubException as exc:
        if exc.status == 404:
            return None
        raise
    except UnicodeDecodeError:
        return None


def _fetch_pr(g: Github, repo_full_name: str, pr_number: int, max_files: int) -> dict[str, Any]:
    repo = g.get_repo(repo_full_name)
    pr = repo.get_pull(pr_number)
    # Diff against the merge base, which is what GitHub's "Files changed" tab shows.
    merge_base = repo.compare(pr.base.sha, pr.head.sha).merge_base_commit.sha
    files = []
    for f in pr.get_files()[:max_files]:
        supported = spec_for_path(f.filename) is not None
        old_path = f.previous_filename or f.filename
        files.append({
            "change": FileChange(f.filename, f.status, f.additions, f.deletions, f.patch, f.previous_filename),
            "old": _read(repo, old_path, merge_base) if supported and f.status != "added" else None,
            "new": _read(repo, f.filename, pr.head.sha) if supported and f.status != "removed" else None,
        })
    return {"title": pr.title, "body": pr.body or "", "head_sha": pr.head.sha,
            "additions": pr.additions, "deletions": pr.deletions, "files": files}


async def analyze_pr_diff(gh: GitHubClient, repo_full_name: str, pr_number: int) -> PRDiffAnalysis:
    raw = await gh.run(lambda g: _fetch_pr(g, repo_full_name, pr_number, get_settings().pr_max_files))
    analysis = PRDiffAnalysis(
        title=raw["title"], body=raw["body"], head_sha=raw["head_sha"],
        total_additions=raw["additions"], total_deletions=raw["deletions"],
    )
    for item in raw["files"]:
        change: FileChange = item["change"]
        analysis.changed_files.append(change)
        if item["old"] is None and item["new"] is None:
            continue
        try:
            added, modified, deleted = await asyncio.to_thread(
                diff_symbols, repo_full_name, change.path, item["old"], item["new"], change.previous_path
            )
        except (ParseError, ValueError, RecursionError) as exc:
            logger.warning("could not parse changed file", extra={"file_path": change.path, "error": str(exc)})
            continue
        analysis.added_symbols.extend(added)
        analysis.modified_symbols.extend(modified)
        analysis.deleted_symbols.extend(deleted)
    logger.info(
        "pr diff analysed",
        extra={"pr": pr_number, "files": len(analysis.changed_files), "added": len(analysis.added_symbols),
               "modified": len(analysis.modified_symbols), "deleted": len(analysis.deleted_symbols)},
    )
    return analysis
