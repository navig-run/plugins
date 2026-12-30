"""Player extras: speed, autoplay, lyrics/comments parsing, stats and M3U (hermetic)."""

from __future__ import annotations

import re

from pathlib import Path

import pytest

from navig_youtube_music import extras
from navig_youtube_music.errors import MusicError


class FakeSession:
    """Scripted CDP session for the player-page helpers."""

    def __init__(self, *, rate: float = 1.0, autoplay: bool = True,
                 lyrics_text: str = "line one\nline two\nSource: Musixmatch",
                 comment_rows=None) -> None:
        self.rate = rate
        self.autoplay = autoplay
        self.lyrics_text = lyrics_text
        self.comment_rows = comment_rows if comment_rows is not None else [
            {"author": "Ada", "lines": ["great track"]}
        ]

    def evaluate(self, expression, *, await_promise=True):
        if "getPlaybackRate" in expression:
            return self.rate
        if "setPlaybackRate" in expression:
            match = re.search(r"\)\(([0-9.]+)\)$", expression.strip())
            if match:
                self.rate = float(match.group(1))
            return True
        if "MUSIC_PAGE_TYPE_TRACK_LYRICS" in expression:
            return self.lyrics_text
        if "ytd-comment-thread-renderer" in expression:
            return self.comment_rows
        if "ytmusic-player-page" in expression and "getClientRects" in expression:
            return True
        if "tp-yt-paper-tab" in expression and "tab.click" in expression:
            return True
        if "aria-selected" in expression and "tp-yt-paper-tab" in expression:
            return True
        if "tp-yt-paper-toggle-button" in expression and "toggle.click" in expression:
            self.autoplay = not self.autoplay
            return True
        if "tp-yt-paper-toggle-button" in expression:
            return [{"i": 0, "checked": self.autoplay, "label": "Autoplay"}]
        if "getBoundingClientRect" in expression:
            return {"x": 10.0, "y": 10.0}
        return None

    def call(self, method, params=None):
        if method == "Input.dispatchMouseEvent" and (params or {}).get("type") == "mouseReleased":
            pass
        return {}

    def dispatch_navigation(self, endpoint):
        return {"ok": True}

    def wait_for_js(self, expression, *, timeout=12.0, interval=0.35):
        return True


def test_speed_read_and_set_verify_the_rate():
    session = FakeSession(rate=1.0)
    assert extras.speed_read(session) == 1.0
    result = extras.speed_set(session, 1.5)
    assert result["changed"] is True
    assert result["after"] == 1.5


def test_speed_rejects_out_of_range():
    with pytest.raises(MusicError) as caught:
        extras.speed_set(FakeSession(), 3.0)
    assert caught.value.code == "INVALID_INPUT"


def test_autoplay_reads_and_flips_the_switch():
    session = FakeSession(autoplay=True)
    assert extras.autoplay_state(session)["enabled"] is True
    result = extras.autoplay_set(session, False)
    assert result["before"] is True
    assert result["after"] is False
    assert result["changed"] is True


def test_lyrics_strips_the_source_line():
    payload = extras.lyrics(FakeSession())
    assert payload["lines"] == ["line one", "line two"]
    assert payload["source"] == "Musixmatch"


def test_comments_returns_rendered_rows_without_claiming_completeness():
    payload = extras.comments(FakeSession(), limit=5)
    assert payload["count"] == 1
    assert payload["comments"][0]["author"] == "Ada"
    assert payload["complete"] is False


def test_listening_stats_counts_observed_events():
    events = [
        {"type": "track_changed", "timestamp": "2026-10-21T10:00:00Z",
         "data": {"track_id": "a", "title": "A", "artists": ["X"]}},
        {"type": "track_changed", "timestamp": "2026-10-21T10:04:00Z",
         "data": {"track_id": "a", "title": "A", "artists": ["X"]}},
        {"type": "playback_started", "timestamp": "2026-10-21T10:04:01Z",
         "data": {"track_id": "a", "title": "A", "artists": ["X"]}},
        {"type": "track_changed", "timestamp": "2026-10-21T11:00:00Z",
         "data": {"track_id": "b", "title": "B", "artists": ["Y"]}},
    ]
    stats = extras.listening_stats(events)
    assert stats["unique_tracks"] == 2
    assert stats["top_artists"][0]["artist"] in {"X", "Y"}
    assert stats["days"][0]["day"] == "2026-10-21"
    assert stats["complete"] is False
    assert stats["observed_events"] == 4


def test_m3u_round_trip(tmp_path):
    playlist = {
        "title": "NAVIG Test",
        "playlist_id": "PL1",
        "tracks": [
            {"title": "Song One", "subtitle": "Artist One", "duration": "3:45",
             "video_id": "abcdefghijk"},
            {"title": "Song Two", "subtitle": "Artist Two", "duration": "1:02:03",
             "video_id": ""},
        ],
    }
    target = tmp_path / "list.m3u8"
    written = extras.write_m3u(playlist, target)
    assert written["tracks"] == 2
    entries = extras.parse_m3u(target)
    assert entries[0]["artist"] == "Artist One"
    assert entries[0]["title"] == "Song One"
    assert entries[0]["duration_seconds"] == 225
    assert entries[0]["video_id"] == "abcdefghijk"
    assert entries[1]["title"] == "Song Two"
    assert entries[1]["duration_seconds"] == 3723


def test_parse_m3u_requires_a_readable_file(tmp_path):
    with pytest.raises(MusicError) as caught:
        extras.parse_m3u(Path(tmp_path) / "missing.m3u")
    assert caught.value.code == "INVALID_INPUT"


@pytest.mark.parametrize(
    ("text", "expected"),
    [("3:45", 225), ("1:02:03", 3723), ("", 0), ("nope", 0)],
)
def test_duration_parsing(text, expected):
    assert extras._duration_seconds(text) == expected
