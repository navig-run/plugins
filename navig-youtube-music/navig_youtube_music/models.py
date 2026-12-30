"""Typed domain records — one shape for CLI output, JSON export, MCP and tests.

Every record carries ``provenance`` (which transport/observation produced it) because the
mission's rule is "include IDs and provenance where actually observed". Fields that the app
did not provide stay ``None`` — a guessed value is worse than a missing one.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


def _thumbnails(video: dict[str, Any] | None) -> list[dict[str, Any]]:
    rows = (((video or {}).get("thumbnail") or {}).get("thumbnails")) or []
    return [row for row in rows if isinstance(row, dict)]


def _best_thumbnail(video: dict[str, Any] | None, context: dict[str, Any] | None = None) -> str:
    candidates = _thumbnails(video) or _thumbnails((context or {}).get("thumbnail"))
    if not candidates:
        return ""
    best = max(candidates, key=lambda row: (int(row.get("width") or 0), int(row.get("height") or 0)))
    return str(best.get("url") or "")


@dataclass
class Track:
    """A track as the app reports it (``GET /track`` plus ``GET /track/state`` likes)."""

    id: str
    title: str
    artists: list[str] = field(default_factory=list)
    album: str = ""
    duration_seconds: int | None = None
    thumbnail_url: str = ""
    url: str = ""
    video_type: str = ""
    liked: bool | None = None
    disliked: bool | None = None
    provenance: str = "native-api:/track"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_api(
        cls,
        track: dict[str, Any] | None,
        state: dict[str, Any] | None = None,
    ) -> Track | None:
        if not track:
            return None
        video = track.get("video") or {}
        meta = track.get("meta") or {}
        context = track.get("context") or {}
        title = str(video.get("title") or context.get("title") or "").strip()
        if not title:
            return None
        author = str(video.get("author") or context.get("description") or "").strip()
        duration: int | None
        try:
            duration = int(str(meta.get("duration") or video.get("lengthSeconds") or ""))
        except (TypeError, ValueError):
            duration = None
        album = str(((track.get("music") or {}).get("album")) or "").strip()
        state = state or {}
        liked = state.get("liked")
        disliked = state.get("disliked")
        return cls(
            id=str(video.get("videoId") or track.get("id") or ""),
            title=title,
            artists=[author] if author else [],
            album=album,
            duration_seconds=duration,
            thumbnail_url=_best_thumbnail(video, context) or str(meta.get("thumbnail") or ""),
            url=str(context.get("urlCanonical") or ""),
            video_type=str(video.get("musicVideoType") or ""),
            liked=bool(liked) if liked is not None else None,
            disliked=bool(disliked) if disliked is not None else None,
        )


@dataclass
class PlaybackState:
    """``GET /track/state`` — the app's own playback snapshot."""

    track_id: str = ""
    playing: bool = False
    progress_seconds: float = 0.0
    duration_seconds: float = 0.0
    percentage: float = 0.0
    liked: bool = False
    disliked: bool = False
    loop: bool = False
    accent: str = ""
    event_type: str = ""
    started_at: float = 0.0
    provenance: str = "native-api:/track/state"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_api(cls, state: dict[str, Any] | None) -> PlaybackState:
        state = state or {}
        return cls(
            track_id=str(state.get("id") or ""),
            playing=bool(state.get("playing", False)),
            progress_seconds=float(state.get("progress") or 0.0),
            duration_seconds=float(state.get("duration") or 0.0),
            percentage=float(state.get("percentage") or 0.0),
            liked=bool(state.get("liked", False)),
            disliked=bool(state.get("disliked", False)),
            loop=bool(state.get("loop", False)),
            accent=str(state.get("accent") or ""),
            event_type=str(state.get("eventType") or ""),
            started_at=float(state.get("startedAt") or 0.0),
        )


@dataclass
class QueueItem:
    index: int
    video_id: str = ""
    title: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Queue:
    items: list[QueueItem] = field(default_factory=list)
    count: int = 0
    store_hooked: bool = False
    provenance: str = "native-api:/nav/queue"

    def as_dict(self) -> dict[str, Any]:
        return {
            "items": [item.as_dict() for item in self.items],
            "count": self.count,
            "store_hooked": self.store_hooked,
            "provenance": self.provenance,
        }


@dataclass
class SearchCandidate:
    """One row of a search/library page, typed from the app's rendered data."""

    title: str
    kind: str  # song | album | artist | playlist | unknown
    video_id: str = ""
    browse_id: str = ""
    playlist_id: str = ""
    page_type: str = ""
    subtitle: str = ""
    duration: str = ""
    href: str = ""
    index: int = 0
    provenance: str = "cdp:search"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def id(self) -> str:
        return self.video_id or self.browse_id or self.playlist_id

    @property
    def playable_id(self) -> str:
        """What the native API needs: a videoId for songs, a playlistId for albums/playlists."""
        if self.kind == "song":
            return self.video_id
        if self.kind in ("album", "playlist"):
            return self.playlist_id
        return ""


@dataclass
class HistoryEntry:
    title: str
    video_id: str = ""
    artists: str = ""
    time_group: str = ""
    position: int = 0
    provenance: str = "cdp:history"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HistoryReport:
    source: str
    entries: list[HistoryEntry] = field(default_factory=list)
    complete: bool = False
    observed_since: str = ""
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "complete": self.complete,
            "observed_since": self.observed_since,
            "note": self.note,
            "entries": [entry.as_dict() for entry in self.entries],
        }


def normalize_text(value: str) -> str:
    """Case/punctuation-insensitive form used for matching titles and artists."""
    import re  # noqa: PLC0415 - tiny, keeps the module import light

    lowered = (value or "").casefold()
    lowered = lowered.replace("&", " and ")
    return re.sub(r"[^0-9a-z\u0400-\u04ff\u00c0-\u024f]+", " ", lowered).strip()
