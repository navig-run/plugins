"""`navig video shrink` — originals survive every path that does not end in a verified copy."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_video import shrink as S
from navig_video.commands.video import video_app

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg")

KW = {"min_mb": 0, "min_mbps": 0, "encoder": "x265", "preset": "ultrafast", "quality": 32}


@pytest.fixture
def clip(tmp_path: Path) -> Path:
    path = tmp_path / "lib" / "clip.mp4"
    path.parent.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x240:d=2",
                    "-f", "lavfi", "-i", "sine=d=2", "-c:v", "libx264", "-qp", "0", "-c:a", "aac",
                    "-shortest", str(path)], check=True)
    return path


def test_dry_run_writes_nothing(clip: Path) -> None:
    items = S.shrink(clip.parent, **KW)
    assert [i.status for i in items] == ["would-encode"]
    assert os.listdir(clip.parent) == ["clip.mp4"]


def test_copy_beside_original_then_resume(clip: Path) -> None:
    original = clip.read_bytes()
    first = S.shrink(clip.parent, apply=True, **KW)
    assert [i.status for i in first] == ["shrunk"] and first[0].after < first[0].before
    assert clip.read_bytes() == original
    info = S.probe(Path(first[0].output))
    assert info["codec"] == "hevc" and info["streams"] == {"video": 1, "audio": 1}
    again = S.shrink(clip.parent, apply=True, **KW)
    assert {i.status for i in again} == {"skipped"}


def test_replace_parks_the_original(clip: Path) -> None:
    original = clip.read_bytes()
    item = S.shrink(clip.parent, apply=True, replace=True, **KW)[0]
    parked = clip.parent / ".trash" / "video-shrink" / "clip.mp4"
    assert item.status == "replaced" and parked.read_bytes() == original
    assert S.probe(clip)["codec"] == "hevc"
    assert (parked.parent / "manifest.jsonl").is_file()


def test_failed_check_keeps_the_original(clip: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = clip.read_bytes()
    monkeypatch.setattr(S, "verify", lambda *_: "duration differs")
    result = CliRunner().invoke(video_app, ["shrink", str(clip.parent), "--apply", "--replace", "--encoder",
                                            "x265", "--preset", "ultrafast", "--min-mb", "0", "--min-mbps", "0"])
    assert result.exit_code == 1
    assert clip.read_bytes() == original and os.listdir(clip.parent) == ["clip.mp4"]


def test_skips_low_bitrate_and_refuses_to_overwrite_in_trash(clip: Path, tmp_path: Path) -> None:
    assert S.shrink(clip, min_mb=0, min_mbps=10_000)[0].detail.startswith("low bitrate")
    (tmp_path / "taken").write_bytes(b"x")
    with pytest.raises(FileExistsError):
        S.move_verified(clip, tmp_path / "taken")
    assert clip.exists()


def test_convert_and_thumb(clip: Path) -> None:
    converted = S.transcode(clip, "mkv")
    assert converted.is_file() and clip.is_file()
    assert S.transcode(clip, "mkv") != converted
    assert S.thumbnail(clip, at=60).stat().st_size > 0
