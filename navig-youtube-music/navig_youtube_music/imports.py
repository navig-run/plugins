"""Inspect a local music folder and match it against YouTube Music (read-only).

This is the bridge between *files* and *the library* that does not need an upload: read the
tags and duration of the operator's own files, search the app's catalog for the same track,
and report candidates. Nothing is written here — playback, liking or uploading are separate
commands with their own confirmations, because "find the track" must never silently become
"change something".

Matching is deliberately conservative: an exact title plus an artist substring is ``high``;
title-only is ``medium``; anything else is left unresolved with the candidates attached.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import download as downloadmod
from .errors import FILE_NOT_FOUND, MusicError

#: Local containers worth indexing (the same set the uploader accepts, plus nothing exotic).
LOCAL_AUDIO_FORMATS = {".mp3", ".m4a", ".flac", ".ogg", ".wma", ".alac", ".wav"}


def scan_paths(paths: list[str | Path]) -> list[Path]:
    files: list[Path] = []
    for raw in paths:
        path = Path(raw).expanduser()
        if not path.exists():
            raise MusicError(FILE_NOT_FOUND, f"no such file or directory: {path}")
        if path.is_dir():
            files.extend(
                sorted(
                    child
                    for child in path.rglob("*")
                    if child.is_file() and child.suffix.lower() in LOCAL_AUDIO_FORMATS
                )
            )
        elif path.suffix.lower() in LOCAL_AUDIO_FORMATS:
            files.append(path)
    unique: list[Path] = []
    seen: set[str] = set()
    for path in files:
        key = str(path.resolve())
        if key not in seen:
            seen.add(key)
            unique.append(path)
    if not unique:
        raise MusicError(
            FILE_NOT_FOUND,
            "no local audio files were found",
            f"Supported containers: {', '.join(sorted(LOCAL_AUDIO_FORMATS))}",
        )
    return unique


def _norm(text: str) -> str:
    return " ".join(str(text or "").lower().replace("\u2019", "'").split())


def _confidence(title: str, artist: str, candidate: dict[str, Any]) -> str:
    want_title = _norm(title)
    have_title = _norm(candidate.get("title", ""))
    if not want_title or not have_title:
        return "low"
    if want_title == have_title:
        subtitle = _norm(candidate.get("subtitle", ""))
        if not artist or _norm(artist) in subtitle or subtitle in _norm(artist):
            return "high"
        return "medium"
    if want_title in have_title or have_title in want_title:
        return "medium" if not artist or _norm(artist) in _norm(candidate.get("subtitle", "")) else "low"
    return "low"


def import_local(service: Any, paths: list[str | Path], *, limit: int = 5) -> dict[str, Any]:
    """Probe local files and search the app for matching tracks. Read-only."""
    files = scan_paths(paths)
    limit = max(1, min(int(limit), 20))
    entries: list[dict[str, Any]] = []
    matched = 0
    unresolved: list[str] = []
    for path in files:
        try:
            info = downloadmod.probe_audio(path)
        except MusicError as exc:
            entries.append({"path": str(path), "error": exc.as_dict()})
            unresolved.append(str(path))
            continue
        tags = info.get("tags") or {}
        title = tags.get("title") or path.stem
        artist = tags.get("artist", "")
        query = f"{artist} {title}".strip() or title
        candidates: list[dict[str, Any]] = []
        warning = ""
        try:
            result = service.search(query, kind="song", limit=limit)
            candidates = result.get("candidates") or []
        except MusicError as exc:
            warning = f"search failed: {exc}"
        ranked = []
        for candidate in candidates:
            confidence = _confidence(title, artist, candidate)
            if confidence in {"high", "medium"}:
                ranked.append({**candidate, "confidence": confidence})
        ranked.sort(key=lambda row: {"high": 0, "medium": 1}.get(row.get("confidence", "low"), 2))
        if ranked:
            matched += 1
        else:
            unresolved.append(str(path))
        entries.append(
            {
                "path": str(path),
                "bytes": info["bytes"],
                "duration_seconds": info["duration_seconds"],
                "codec": info["codec"],
                "tags": tags,
                "query": query,
                "matches": ranked[:limit],
                "confidence": ranked[0]["confidence"] if ranked else "none",
                "warnings": [warning] if warning else [],
            }
        )
    return {
        "files": entries,
        "count": len(entries),
        "matched": matched,
        "unresolved": unresolved,
        "transport": "ffprobe + cdp:search",
        "complete": matched == len(entries),
        "note": "read-only: nothing was played, liked or uploaded by this command",
        "provenance": "ffprobe:tags + cdp:search",
    }
