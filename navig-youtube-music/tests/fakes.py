"""Fakes for the two transports — no app, no network, no Playwright.

The service is tested against a **state machine** fake of the native API: each mutation changes
the fake state the way the real app does, so verification logic is exercised for real (a fake
that always reports the requested state would pass every verification test while proving
nothing). The counterpart-id behaviour and the two-step playlist switch are copied from the
measured live app.
"""

from __future__ import annotations

import copy
from typing import Any

from navig_youtube_music.errors import MusicError


def _track(video_id: str = "aaaAAABBBcc", title: str = "Test Track", artist: str = "Tester",
           album: str = "", list_id: str = "RDAMVMtest") -> dict[str, Any]:
    return {
        "video": {
            "videoId": video_id,
            "title": title,
            "author": artist,
            "lengthSeconds": "200",
            "musicVideoType": "MUSIC_VIDEO_TYPE_ATV",
            "thumbnail": {"thumbnails": [{"url": "https://i.ytimg.com/x.jpg", "width": 100}]},
        },
        "context": {
            "urlCanonical": f"https://music.youtube.com/watch?v={video_id}&list={list_id}&index=0",
            "title": title,
            "description": artist,
        },
        "meta": {"duration": 200, "thumbnail": "https://i.ytimg.com/x.jpg"},
        "music": ({"album": album} if album else {}),
    }


class FakeNativeApi:
    """A small but faithful state machine for the app's native API."""

    transport = "native-api"

    #: How many polls a playlist switch takes before it reports the new context/playing.
    PLAYLIST_SWITCH_POLLS = 1

    def __init__(self, *, token: str = "test-token", auth_required: bool = True) -> None:
        self.token = token
        self.auth_required = auth_required
        self.calls: list[tuple[str, Any]] = []
        self.track_id = "aaaAAABBBcc"
        self.title = "Test Track"
        self.playing = True
        self.progress = 10.0
        self.duration = 200.0
        self.liked = False
        self.disliked = False
        self.loop = False
        self.volume_level = 55
        self.queue_items = [{"index": 0, "videoId": self.track_id, "title": self.title}]
        self.context_list = "RDAMVMtest"
        self._pending_playlist: str | None = None
        self._pending_switch = 0
        self.fail_next: str | None = None
        self.queue_counterpart: dict[str, str] = {}
        self.raise_on: dict[str, MusicError] = {}
        self.auth_code: str | None = None
        self.auth_token = "paired-token"

    # -- helpers ------------------------------------------------------------
    def _record(self, name: str, payload: Any = None) -> None:
        self.calls.append((name, payload))
        if name in self.raise_on:
            raise self.raise_on[name]

    def _maybe_advance(self) -> None:
        if self._pending_playlist and self._pending_switch > 0:
            self._pending_switch -= 1
            if self._pending_switch == 0:
                self.context_list = self._pending_playlist
                self.track_id = "plTrack0001"
                self.title = "Playlist Track"
                self.playing = True
                self.progress = 0.0
                self._pending_playlist = None

    # -- identity -----------------------------------------------------------
    def root(self) -> dict[str, Any]:
        return {
            "name": "YTMDesktop2 Api",
            "channel": "beta",
            "authRequired": self.auth_required,
            "routes": ["api/track", "api/track/state"],
        }

    def verify_identity(self) -> dict[str, Any]:
        return {
            "name": "YTMDesktop2 Api",
            "channel": "beta",
            "auth_required": self.auth_required,
            "routes": [],
            "port": 13091,
        }

    # -- reads --------------------------------------------------------------
    def track(self) -> dict[str, Any]:
        self._maybe_advance()
        return _track(self.track_id, self.title, list_id=self.context_list)

    def state(self) -> dict[str, Any]:
        self._maybe_advance()
        return {
            "id": self.track_id,
            "playing": self.playing,
            "progress": self.progress,
            "duration": self.duration,
            "liked": self.liked,
            "disliked": self.disliked,
            "loop": self.loop,
            "percentage": (self.progress / self.duration * 100) if self.duration else 0,
            "eventType": "state",
            "accent": "#aabbcc",
            "startedAt": 0.0,
        }

    def queue(self) -> dict[str, Any]:
        return {
            "items": copy.deepcopy(self.queue_items),
            "count": len(self.queue_items),
            "storeHooked": True,
        }

    def volume_read(self) -> int:
        return self.volume_level

    # -- playback -----------------------------------------------------------
    def play(self) -> dict[str, Any]:
        self._record("play")
        self.playing = True
        return {"isPlaying": True, "time": self.progress}

    def pause(self) -> dict[str, Any]:
        self._record("pause")
        self.playing = False
        return {"isPlaying": False, "time": self.progress}

    def toggle(self) -> dict[str, Any]:
        self._record("toggle")
        self.playing = not self.playing
        return {"isPlaying": self.playing, "time": self.progress}

    def next(self) -> Any:
        self._record("next")
        if self.fail_next == "next":
            return None
        self.track_id = "nextTrack001"
        self.title = "Next Track"
        self.progress = 0.0
        return None

    def previous(self) -> Any:
        self._record("previous")
        if self.progress > 3:
            self.progress = 0.0  # YouTube's "restart first" behaviour
        else:
            self.track_id = "prevTrack001"
            self.title = "Previous Track"
        return None

    def seek(self, milliseconds: int, *, absolute: bool = True) -> Any:
        self._record("seek", milliseconds)
        target = milliseconds / 1000.0
        self.progress = max(0.0, target if absolute else self.progress + target)
        return None

    def volume(self, level: int) -> int:
        self._record("volume", level)
        self.volume_level = max(0, min(100, int(level)))
        return self.volume_level

    def repeat(self) -> dict[str, Any]:
        self._record("repeat")
        self.loop = not self.loop
        return {"loop": self.loop, "isPlaying": self.playing, "time": self.progress}

    def shuffle(self) -> dict[str, Any]:
        self._record("shuffle")
        return {"shuffle": True, "isPlaying": self.playing}

    def like(self, liked: bool) -> bool:
        self._record("like", liked)
        self.liked = bool(liked)
        if self.fail_next == "like":
            self.liked = not liked
        return self.liked

    def dislike(self, disliked: bool) -> bool:
        self.disliked = bool(disliked)
        return self.disliked

    # -- navigation / queue -------------------------------------------------
    def watch(self, video_id: str, playlist_id: str | None = None) -> Any:
        self._record("watch", (video_id, playlist_id))
        if self.fail_next == "watch":
            return None
        self.track_id = video_id
        self.title = "Watched Track"
        self.playing = True
        self.progress = 0.0
        self.context_list = playlist_id or "RDAMVMtest"
        return None

    def playlist(self, playlist_id: str, *, play: bool = False) -> Any:
        self._record("playlist", (playlist_id, play))
        if self.fail_next == "playlist":
            return None
        self._pending_playlist = playlist_id
        self._pending_switch = self.PLAYLIST_SWITCH_POLLS
        return None

    def channel(self, *, channel_id: str = "", handle: str = "") -> Any:
        self._record("channel", (channel_id, handle))
        return None

    def queue_add(self, *, video_id: str = "", playlist_id: str = "") -> Any:
        self._record("queue_add", (video_id, playlist_id))
        if self.fail_next == "queue_add":
            return None
        queued = self.queue_counterpart.get(video_id, video_id)
        self.queue_items.append(
            {"index": len(self.queue_items), "videoId": queued, "title": "Queued Track"}
        )
        return {"ok": True, "videoId": queued}

    def queue_clear(self) -> Any:
        self._record("queue_clear")
        self.queue_items = []
        return {"ok": True}

    def home(self) -> Any:
        return {"ok": True}

    def open_url(self, url: str) -> Any:
        return {"ok": True}

    # -- pairing (unauthenticated) -----------------------------------------
    def auth_request_code(self, app_id: str, app_name: str, app_version: str) -> str:
        self.auth_code = "ABC123"
        return self.auth_code

    def auth_request(self, app_id: str, code: str, *, timeout: float = 36.0) -> str:
        if code != self.auth_code:
            raise MusicError("API_FORBIDDEN", "invalid code")
        return self.auth_token


class FakeCDPSession:
    """Records navigation/eval calls and replays scripted JS results by substring."""

    def __init__(self, responses: list[tuple[str, Any]] | None = None) -> None:
        self.responses = responses or []
        self.evaluated: list[str] = []
        self.dispatched: list[dict[str, Any]] = []
        self.closed = False
        self.opened = False

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_exc):
        self.close()

    def start(self):
        self.opened = True
        return self

    def close(self):
        self.closed = True

    def verify_page(self) -> dict[str, Any]:
        return {"port": 9331, "ready": True, "url": "https://music.youtube.com/"}

    def evaluate(self, expression: str, *, await_promise: bool = True):
        self.evaluated.append(expression)
        for needle, value in self.responses:
            if needle in expression:
                return value
        raise AssertionError(f"unexpected expression: {expression[:200]}")

    def dispatch_navigation(self, endpoint: dict[str, Any]) -> dict[str, Any]:
        self.dispatched.append(endpoint)
        return {"ok": True, "endpoint": endpoint}

    def wait_for_js(self, expression: str, *, timeout: float = 12.0, interval: float = 0.35):
        for needle, value in self.responses:
            if needle in expression:
                return value
        return True

    def screenshot(self, path, *, full_page: bool = False):
        from pathlib import Path

        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x89PNG\r\n\x1a\n" + b"fake")
        return {"ok": True, "path": str(target), "bytes": target.stat().st_size,
                "transport": "cdp", "via": "cdp-page-screenshot", "fallback": False}


class _Credential:
    def __init__(self, data):
        self.id = "cred"
        self.data = data


class FakeVault:
    def __init__(self):
        self.credential = None

    def get(self, label, caller=""):
        return self.credential

    def add(self, provider, credential_type, data, metadata=None):
        self.credential = _Credential(data)
        return self.credential

    def update(self, credential_id, data):
        self.credential = _Credential(data)

    def delete(self, credential_id):
        self.credential = None
        return True
