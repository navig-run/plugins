"""Local import: tag probing, conservative matching, read-only behaviour (hermetic)."""

from __future__ import annotations

import pytest

from navig_youtube_music import download as downloadmod
from navig_youtube_music import imports as importmod
from navig_youtube_music.errors import MusicError


class FakeSearchService:
    """Only what import_local uses: a scripted search."""

    def __init__(self, candidates):
        self.candidates = candidates
        self.queries: list[str] = []

    def search(self, query, *, kind=None, limit=10):
        self.queries.append(query)
        return {"query": query, "kind": kind or "song", "candidates": self.candidates[:limit]}


def _probe(title: str, artist: str, duration: float = 200.0):
    def probe(_path):
        return {
            "path": str(_path),
            "bytes": 10,
            "sha256": "abc",
            "format_name": "mp3",
            "duration_seconds": duration,
            "codec": "mp3",
            "sample_rate": 44100,
            "channels": 2,
            "tags": {"title": title, "artist": artist},
            "has_cover": True,
            "provenance": "ffprobe",
        }

    return probe


def _make_file(tmp_path, name="song.mp3"):
    path = tmp_path / name
    path.write_bytes(b"fake")
    return path


def test_exact_title_and_artist_is_high_confidence(tmp_path, monkeypatch):
    monkeypatch.setattr(downloadmod, "probe_audio", _probe("One More Time", "Daft Punk"))
    service = FakeSearchService(
        [{"title": "One More Time", "subtitle": "Song • Daft Punk · 1B plays", "video_id": "abc"}]
    )
    result = importmod.import_local(service, [_make_file(tmp_path)])
    assert result["matched"] == 1
    assert result["files"][0]["confidence"] == "high"
    assert result["files"][0]["matches"][0]["video_id"] == "abc"
    assert result["complete"] is True
    assert result["note"].startswith("read-only")


def test_title_only_match_is_medium_and_unresolved_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(downloadmod, "probe_audio", _probe("Some Song", "Unknown Artist"))
    service = FakeSearchService(
        [{"title": "Some Song", "subtitle": "Song • Someone Else", "video_id": "abc"}]
    )
    result = importmod.import_local(service, [_make_file(tmp_path)])
    assert result["files"][0]["confidence"] == "medium"
    assert result["matched"] == 1


def test_no_matching_candidate_is_unresolved(tmp_path, monkeypatch):
    monkeypatch.setattr(downloadmod, "probe_audio", _probe("Missing Track", "Nobody"))
    service = FakeSearchService(
        [{"title": "Other Song", "subtitle": "Song • Other", "video_id": "zzz"}]
    )
    result = importmod.import_local(service, [_make_file(tmp_path)])
    assert result["matched"] == 0
    assert result["unresolved"]
    assert result["complete"] is False


def test_search_failure_is_reported_as_a_warning_not_a_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(downloadmod, "probe_audio", _probe("Song", "Artist"))

    class Broken(FakeSearchService):
        def search(self, query, *, kind=None, limit=10):
            raise MusicError("CDP_UNAVAILABLE", "no page")

    result = importmod.import_local(Broken([]), [_make_file(tmp_path)])
    assert result["files"][0]["warnings"]
    assert result["matched"] == 0


def test_scan_paths_reports_empty_directories(tmp_path):
    with pytest.raises(MusicError) as caught:
        importmod.scan_paths([str(tmp_path)])
    assert caught.value.code == "FILE_NOT_FOUND"
