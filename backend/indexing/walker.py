from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from core.config import get_settings
from core.logging import get_logger
from indexing.ast_parser import LanguageSpec, spec_for_path

logger = get_logger("indexing.walker")

_BINARY_SNIFF_BYTES = 8192


@dataclass(frozen=True)
class SourceFile:
    absolute_path: Path
    relative_path: str  # POSIX-style, relative to repo root
    spec: LanguageSpec


def _is_binary(path: Path) -> bool:
    with path.open("rb") as fh:
        return b"\x00" in fh.read(_BINARY_SNIFF_BYTES)


def walk_repo(root: Path) -> Iterator[SourceFile]:
    settings = get_settings()
    skip_dirs = set(settings.skip_dirs)
    for dirpath, dirnames, filenames in os.walk(root):
        # Prune in place so os.walk never descends into skipped trees.
        dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith(".")]
        for filename in filenames:
            path = Path(dirpath) / filename
            relative = path.relative_to(root).as_posix()
            spec = spec_for_path(relative)
            if spec is None or path.is_symlink():
                continue
            try:
                if path.stat().st_size > settings.max_file_size_bytes or _is_binary(path):
                    continue
            except OSError as exc:
                logger.warning("cannot stat file, skipping", extra={"file_path": relative, "error": str(exc)})
                continue
            yield SourceFile(path, relative, spec)
