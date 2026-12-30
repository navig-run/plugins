"""Discovery: what is actually in the corpus folder, and what must never be opened.

READ-ONLY BY CONSTRUCTION
-------------------------
Nothing here writes, moves, renames or deletes anything under the source root. The corpus
is evidence; an ingest tool that mutates it is destroying the thing it was hired to
preserve. `--dry-run` and a real run walk the exact same code path.

WHAT IS SKIPPED, AND WHY
------------------------
  * the container itself and its sidecars — re-ingesting your own index is a loop;
  * devices, FIFOs and sockets — reading `/dev/random` is not an import;
  * symlinks that resolve outside the root — a link to `C:\\` is not corpus;
  * multi-volume continuations (`.002`+ …) — the leading part carries the set;
  * empty files — recorded as a skipped source, not a failure.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import archives

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

SKIP_DIRS = {".git", ".svn", "__pycache__", "node_modules", ".venv", "venv"}
CONTAINER_SUFFIXES = {".csdb", ".csdb-wal", ".csdb-shm", ".csdb-journal", ".kdf"}


@dataclass(slots=True)
class Candidate:
    path: Path
    kind: str            # "file" | "archive"
    size: int
    archive_kind: str | None = None
    skip_reason: str = ""

    @property
    def ingestible(self) -> bool:
        return not self.skip_reason


def iter_candidates(
    root: Path,
    *,
    exclude: Iterable[Path] = (),
    max_depth: int = 64,
) -> Iterator[Candidate]:
    """Walk a directory (or a single file) and yield corpus candidates in a stable order."""
    excluded = {p.resolve() for p in exclude}
    if root.is_file():
        candidate = _candidate(root)
        if candidate:
            yield candidate
        return
    base_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        if len(current.parts) - base_depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            path = current / name
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved in excluded:
                continue
            candidate = _candidate(path)
            if candidate:
                yield candidate


def _candidate(path: Path) -> Candidate | None:
    name = path.name
    if name.startswith(".") and path.suffix.lower() in CONTAINER_SUFFIXES:
        return None
    if path.suffix.lower() in CONTAINER_SUFFIXES:
        return None
    if archives.looks_like_special_file(path):
        return Candidate(path, "file", 0, skip_reason="not a regular file")
    try:
        size = path.stat().st_size
    except OSError as exc:
        return Candidate(path, "file", 0, skip_reason=f"unreadable: {exc}")
    if size == 0:
        return Candidate(path, "file", 0, skip_reason="empty file")
    index = archives.volume_index(path)
    if index is not None and index > 1:
        return Candidate(path, "file", size,
                         skip_reason=f"continuation of a multi-volume set ({index:03d})")
    kind = archives.archive_kind(path)
    if kind:
        reason = archives.refused_archive_reason(path) or ""
        return Candidate(path, "archive", size, archive_kind=kind, skip_reason=reason)
    return Candidate(path, "file", size)


def expand(targets: Sequence[Path], *, exclude: Iterable[Path] = ()) -> list[Candidate]:
    """Resolve every target to candidates, de-duplicated by real path, order preserved."""
    seen: set[Path] = set()
    out: list[Candidate] = []
    for target in targets:
        path = target.expanduser()
        if not path.exists():
            out.append(Candidate(path, "file", 0, skip_reason="path does not exist"))
            continue
        for candidate in iter_candidates(path, exclude=exclude):
            try:
                key = candidate.path.resolve()
            except OSError:
                key = candidate.path
            if key in seen:
                continue
            seen.add(key)
            out.append(candidate)
    return out


def estimate_work(candidates: Sequence[Candidate]) -> dict[str, object]:
    """What a dry run reports: counts, bytes, and every refusal with its reason."""
    by_kind: dict[str, int] = {}
    refused: list[dict[str, str]] = []
    total = 0
    for candidate in candidates:
        if candidate.skip_reason:
            refused.append({"path": str(candidate.path), "reason": candidate.skip_reason})
            continue
        by_kind[candidate.kind] = by_kind.get(candidate.kind, 0) + 1
        total += candidate.size
    return {
        "files": sum(by_kind.values()),
        "by_kind": by_kind,
        "bytes": total,
        "refused": refused,
    }
