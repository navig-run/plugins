"""Folder sizes that do not count a hard-linked file twice."""
from __future__ import annotations

import os
from pathlib import Path

from navig_disk.fsops import _long, is_link

# Folders that usually hold links to files stored elsewhere in the same tree. They are
# measured last, so the bytes are credited to the folder that owns the content.
LINK_VIEWS = ("_organized", "_views", ".mediaexplorer")


def _files(root: str, errors: list[str]):
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                items = list(entries)
        except OSError:
            errors.append(current)
            continue
        for entry in items:
            if is_link(entry.path):
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)
            else:
                yield entry


def _measure(entries, seen: set, exact: bool, errors: list[str]) -> dict:
    row = {"files": 0, "bytes": 0}
    if exact:
        row.update(unique_bytes=0, linked_files=0)
    for entry in entries:
        try:
            # os.stat, not entry.stat(): Windows leaves the file id at 0 in a listing.
            info = os.stat(entry.path, follow_symlinks=False) if exact else entry.stat(follow_symlinks=False)
        except OSError:
            errors.append(entry.path)
            continue
        row["files"] += 1
        row["bytes"] += info.st_size
        if not exact:
            continue
        key = (info.st_dev, info.st_ino) if info.st_ino else None
        if key is not None and key in seen:
            row["linked_files"] += 1
            continue
        if key is not None:
            seen.add(key)
        row["unique_bytes"] += info.st_size
    return row


def measure(path: Path | str, *, exact: bool = False, link_views=LINK_VIEWS) -> dict:
    """Per top-level folder sizes plus totals. Links and junctions are not followed."""
    root = os.path.abspath(os.path.expanduser(str(path)))
    if not os.path.isdir(_long(root)):
        raise NotADirectoryError(root)
    views = {name.lower() for name in link_views}
    with os.scandir(_long(root)) as entries:
        top = list(entries)
    folders = sorted(
        (e for e in top if e.is_dir(follow_symlinks=False) and not is_link(e.path)),
        key=lambda e: (e.name.lower() in views, e.name.lower()),
    )
    loose = [e for e in top if not e.is_dir(follow_symlinks=False) and not is_link(e.path)]
    seen: set = set()
    errors: list[str] = []
    rows = []
    for folder in folders:
        row = _measure(_files(folder.path, errors), seen, exact, errors)
        rows.append({"folder": folder.name, "link_view": folder.name.lower() in views, **row})
    if loose:
        row = _measure(loose, seen, exact, errors)
        rows.append({"folder": "(files here)", "link_view": False, **row})
    keys = ["files", "bytes"] + (["unique_bytes", "linked_files"] if exact else [])
    total = {key: sum(r[key] for r in rows) for key in keys}
    rows.sort(key=lambda r: r["bytes"], reverse=True)
    return {"path": root, "exact": exact, "rows": rows, "total": total, "unreadable": len(errors)}
