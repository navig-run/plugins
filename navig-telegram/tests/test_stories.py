"""Telegram stories: the offline plan (file, length, period, privacy) and the one RPC it sends."""

from __future__ import annotations

import asyncio
import shutil
import subprocess

import pytest

from navig_telegram.stories import StoryError, plan_story, send_story


def _video(path, dur: float, size: str = "720x1280"):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=red:size={size}:rate=25:duration={dur}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


@needs_ffmpeg
def test_plan_reads_the_video_and_refuses_a_long_one(tmp_path):
    ok = plan_story(_video(tmp_path / "s.mp4", 3), caption="Le masque.")
    assert ok.kind == "video" and ok.width == 720 and ok.height == 1280 and 2.9 < ok.duration < 3.2
    assert ok.peer == "me" and ok.period_h == 24 and not ok.notes
    with pytest.raises(StoryError, match="at most 60"):
        plan_story(_video(tmp_path / "long.mp4", 61))
    wide = plan_story(_video(tmp_path / "w.mp4", 1, "1280x720"), period_h=48)
    assert any("vertical" in n for n in wide.notes) and any("Premium" in n for n in wide.notes)


def test_plan_refuses_bad_options(tmp_path):
    img = tmp_path / "a.png"
    img.write_bytes(b"\x89PNG")
    assert plan_story(img).kind == "photo"
    with pytest.raises(StoryError, match="period is one of"):
        plan_story(img, period_h=3)
    with pytest.raises(StoryError, match="privacy is one of"):
        plan_story(img, privacy="everyone")
    (tmp_path / "x.gif").write_bytes(b"G")
    with pytest.raises(StoryError, match="video"):
        plan_story(tmp_path / "x.gif")
    with pytest.raises(StoryError, match="no such file"):
        plan_story(tmp_path / "missing.mp4")


class _Client:
    def __init__(self):
        self.sent = None

    async def upload_file(self, path):
        return f"uploaded:{path}"

    async def get_input_entity(self, peer):
        return f"peer:{peer}"

    async def __call__(self, req):
        self.sent = req
        from telethon.tl import types

        return types.Updates(updates=[types.UpdateStoryID(id=77, random_id=req.random_id)], users=[], chats=[],
                             date=None, seq=0)


def test_send_story_builds_one_public_24h_video_story(tmp_path):
    pytest.importorskip("telethon")
    from telethon.tl import types

    from navig_telegram.stories import StoryPlan

    img = tmp_path / "a.mp4"
    img.write_bytes(b"\x00")
    plan = StoryPlan(str(img), "video", "me", 24, "public", "Le sceau.", duration=12.0, width=1080, height=1920)
    c = _Client()
    res = asyncio.run(send_story(c, plan))
    assert res == {"id": 77, "peer": "me"}
    req = c.sent
    assert req.peer == "peer:me" and req.period == 86400 and req.caption == "Le sceau."
    assert isinstance(req.privacy_rules[0], types.InputPrivacyValueAllowAll)
    attr = req.media.attributes[0]
    assert (attr.w, attr.h, attr.duration, attr.supports_streaming) == (1080, 1920, 12.0, True)
