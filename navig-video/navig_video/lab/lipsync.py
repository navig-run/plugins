"""Lip-synced dubbing: re-time the speaker's mouth to new audio (LatentSync on Replicate).

Give a video and the sound it should say — typically the output of ``navig audio dub``,
whose first audio track is the dub. The picture and that sound are uploaded to Replicate,
LatentSync redraws the mouth region frame by frame to match, and the result comes back with
the new sound. Billed per run (``allow_cloud``); the output is labelled AI-generated.

The model version is pinned: a new upstream version changes the output, so it is adopted
deliberately, not silently.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from navig_video.lab.common import VideoLabError, ffmpeg, out_name, probe

LATENTSYNC = "bytedance/latentsync"
LATENTSYNC_VERSION = "637ce1919f807ca20da3a448ddc2743535d2853649574cd52a933120e9b9e293"  # read 2026-10-16
POLL_S = 5.0
TIMEOUT_S = 1800.0
MAX_S = 120.0


class LipsyncProvider(Protocol):
    async def run(self, video: Path, audio: Path, *, guidance: float, seed: int) -> bytes: ...


class ReplicateLatentSync:
    async def run(self, video: Path, audio: Path, *, guidance: float, seed: int) -> bytes:
        import httpx

        from navig_generate.tools.video_generation import VideoGenerationConfig, VideoGenerator
        from navig_media_core.tools.media_providers import resolve_media_key

        token = resolve_media_key("replicate", "REPLICATE_API_TOKEN")
        if not token:
            raise VideoLabError("no Replicate token — add it with navig vault, or REPLICATE_API_TOKEN")
        gen = VideoGenerator(VideoGenerationConfig(save_locally=False))
        try:
            v_url = await gen.upload_file(video, "video/mp4")
            a_url = await gen.upload_file(audio, "audio/wav")
        finally:
            await gen.close()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.post("https://api.replicate.com/v1/predictions", headers=headers,
                             json={"version": LATENTSYNC_VERSION,
                                   "input": {"video": v_url, "audio": a_url, "guidance_scale": guidance, "seed": seed}})
            if r.status_code >= 400:
                raise VideoLabError(f"Replicate refused the job ({r.status_code}): {r.text[:200]}")
            pred = r.json()
            deadline = time.monotonic() + TIMEOUT_S
            while pred.get("status") not in ("succeeded", "failed", "canceled"):
                if time.monotonic() > deadline:
                    raise VideoLabError("the lip-sync job did not finish in 30 minutes")
                await asyncio.sleep(POLL_S)
                pred = (await c.get(pred["urls"]["get"], headers=headers)).json()
            if pred.get("status") != "succeeded":
                raise VideoLabError(f"the lip-sync job {pred.get('status')}: {pred.get('error')}")
            out = pred.get("output")
            url = out[0] if isinstance(out, list) else out
            if not url:
                raise VideoLabError("the lip-sync job returned no video")
            got = await c.get(str(url), timeout=600)
            got.raise_for_status()
            return got.content


@dataclass
class LipsyncResult:
    source: str
    audio: str
    output: str
    duration_s: float
    audio_s: float

    @property
    def in_sync(self) -> bool:
        return abs(self.duration_s - self.audio_s) <= 0.25

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "in_sync": self.in_sync, "generated": True, "model": f"{LATENTSYNC}:{LATENTSYNC_VERSION[:12]}"}


def lipsync(video: Path | str, *, audio: Path | str | None = None, allow_cloud: bool = False, guidance: float = 1.5,
            seed: int = 7, out_dir: Path | str | None = None, provider: LipsyncProvider | None = None) -> LipsyncResult:
    if not allow_cloud:
        raise VideoLabError("lip-sync uploads the video and sound to Replicate (billed) — allow cloud processing")
    path = Path(video)
    info = probe(path)
    if info.duration > MAX_S:
        raise VideoLabError(f"lip-sync runs on clips up to {MAX_S:.0f} s — cut the scene first")
    prov = provider or ReplicateLatentSync()
    with tempfile.TemporaryDirectory(prefix="navig-lipsync-") as td:
        tmp = Path(td)
        wav = tmp / "sound.wav"
        if audio:
            ffmpeg("-i", str(audio), "-vn", "-ac", "1", "-ar", "16000", str(wav), what="reading the new sound")
        elif info.has_audio:
            ffmpeg("-i", str(path), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", str(wav), what="reading the sound")
        else:
            raise VideoLabError("the video has no sound and no --audio was given — nothing to sync to")
        clip = tmp / "picture.mp4"
        ffmpeg("-i", str(path), "-map", "0:v:0", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
               "-pix_fmt", "yuv420p", str(clip), what="preparing the picture")
        blob = asyncio.run(prov.run(clip, wav, guidance=guidance, seed=seed))
        if not blob:
            raise VideoLabError("the lip-sync service returned no video")
        dst = out_name(path, out_dir, "lipsync", ".mp4")
        dst.write_bytes(blob)
    from navig_audio.enhance.analysis import probe as aprobe

    res = LipsyncResult(str(path), str(audio or path), str(dst), round(probe(dst).duration, 2),
                        round(float(aprobe(Path(audio) if audio else path)["duration_s"]), 2))
    (dst.parent / (dst.name + ".json")).write_text(
        json.dumps({**res.to_dict(), "note": "The mouth movement is AI-generated to match the new sound."}, indent=2),
        encoding="utf-8")
    return res
