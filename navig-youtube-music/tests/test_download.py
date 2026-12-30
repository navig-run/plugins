"""Downloads: naming, provenance, manifests and the policy surface (hermetic)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from navig_youtube_music import download as downloadmod
from navig_youtube_music.errors import MusicError


def test_safe_name_removes_windows_hostile_characters():
    assert downloadmod.safe_name('A<B>C:D"E/F\\G|H?I*J') == "A B C D E F G H I J"
    assert downloadmod.safe_name("  . trailing dots . ") == "trailing dots"
    assert downloadmod.safe_name("") == "track"


def test_engine_reports_missing_when_yt_dlp_is_absent(monkeypatch):
    monkeypatch.setattr(downloadmod, "engine", lambda: downloadmod.Engine("", "", ""))
    with pytest.raises(MusicError) as caught:
        downloadmod._require_engine()
    assert caught.value.code == "ENGINE_MISSING"


def test_engine_reports_missing_ffmpeg(monkeypatch):
    monkeypatch.setattr(
        downloadmod, "engine", lambda: downloadmod.Engine("2026.07.04", "", "/bin/ffprobe")
    )
    with pytest.raises(MusicError) as caught:
        downloadmod._require_engine()
    assert caught.value.code == "FFMPEG_MISSING"


def test_invalid_format_is_rejected_before_any_network_work(monkeypatch):
    monkeypatch.setattr(
        downloadmod, "engine", lambda: downloadmod.Engine("2026.07.04", "/bin/ffmpeg", "/bin/ffprobe")
    )
    with pytest.raises(MusicError) as caught:
        downloadmod.download_track(video_id="abc", fmt="ogg")
    assert caught.value.code == "INVALID_INPUT"


def test_missing_source_is_rejected(monkeypatch):
    with pytest.raises(MusicError) as caught:
        downloadmod.download_track(fmt="mp3")
    assert caught.value.code == "INVALID_INPUT"


def test_provenance_sidecar_marks_a_download_as_not_uploadable(tmp_path):
    audio = tmp_path / "Track.mp3"
    audio.write_bytes(b"not really audio")
    assert downloadmod.is_navig_download(audio) is False
    sidecar = downloadmod._write_sidecar(
        audio,
        {"schema_version": "1.0", "source": {"kind": "ytm-download", "video_id": "abc"}},
    )
    assert sidecar == downloadmod.sidecar_path(audio)
    assert downloadmod.is_navig_download(audio) is True
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    assert payload["source"]["kind"] == "ytm-download"


def test_manifest_merges_by_sha256_and_is_stable(tmp_path):
    manifest = tmp_path / "youtube-music-downloads.json"
    one = {"file": "a.mp3", "sha256": "aaa", "bytes": 1}
    two = {"file": "b.mp3", "sha256": "bbb", "bytes": 2}
    downloadmod.write_manifest(manifest, [one])
    downloadmod.write_manifest(manifest, [two, {"file": "a.mp3", "sha256": "aaa", "bytes": 9}])
    rows = json.loads(manifest.read_text(encoding="utf-8"))
    assert [row["sha256"] for row in rows] == ["aaa", "bbb"]
    assert rows[0]["bytes"] == 9  # last write wins for the same checksum


def test_sha256_matches_hashlib(tmp_path):
    import hashlib

    target = tmp_path / "payload.bin"
    target.write_bytes(b"x" * 1000)
    assert downloadmod.sha256_file(target) == hashlib.sha256(b"x" * 1000).hexdigest()


@pytest.mark.skipif(not shutil.which("ffprobe") or not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_probe_audio_reports_duration_and_tags_for_a_generated_file(tmp_path):
    import subprocess

    target = tmp_path / "tone.mp3"
    subprocess.run(
        [
            "ffmpeg", "-v", "quiet", "-y", "-f", "lavfi", "-i",
            "sine=frequency=440:duration=2", "-metadata", "title=Tone",
            "-metadata", "artist=Tester", str(target),
        ],
        check=True,
        timeout=60,
    )
    info = downloadmod.probe_audio(target)
    assert info["bytes"] > 0
    assert 1.5 <= info["duration_seconds"] <= 2.5
    assert info["tags"]["title"] == "Tone"
    assert info["codec"] == "mp3"


def test_downloads_dir_lives_under_the_navig_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path))
    assert downloadmod.downloads_dir() == Path(tmp_path) / "youtube-music" / "downloads"
