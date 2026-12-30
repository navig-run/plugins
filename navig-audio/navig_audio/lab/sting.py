"""Intro sting: a short branded cue — swell, hit, tail — at an exact length.

ElevenLabs composes from a two-section plan built from the show description (the music
endpoint needs at least 10 s, so it composes 10 s and the sting is cut at the requested
length with a short fade). The result is checked for its exact length and levelled to the
podcast loudness target. ``dry_run`` returns the plan without spending anything.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from navig_audio.lab.common import LabError, ffmpeg, load, out_name, save

MIN_COMPOSE_S = 10.0
MIN_SECTION_MS = 3000
FADE_S = 0.6
TARGET_LUFS = -16.0


class StingProvider(Protocol):
    async def compose(self, plan: dict[str, Any]) -> bytes: ...


class ElevenLabsSting:
    async def compose(self, plan: dict[str, Any]) -> bytes:
        from navig_generate.tools.audio_generation import AudioGenerationConfig, AudioGenerator

        gen = AudioGenerator(AudioGenerationConfig(save_locally=False))
        try:
            res = await gen.generate("podcast sting", kind="music", save=False, composition_plan=plan)
            return res.audio or b""
        finally:
            await gen.close()


@dataclass
class StingResult:
    description: str
    seconds: float
    plan: dict[str, Any]
    output: str | None = None
    measured_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "generated": True}


def build_plan(description: str, seconds: float) -> dict[str, Any]:
    total = int(max(seconds, MIN_COMPOSE_S) * 1000)
    rise = max(MIN_SECTION_MS, int(min(seconds, MIN_COMPOSE_S) * 1000 * 0.45))
    words = [w.strip() for w in description.replace(";", ",").split(",") if w.strip()]
    return {
        "positive_global_styles": [*words[:6], "podcast intro sting", "instrumental", "clean mix", "memorable motif"],
        "negative_global_styles": ["vocals", "singing", "speech", "long intro"],
        "sections": [
            {"section_name": "Swell", "positive_local_styles": ["rising swell", "builds quickly"],
             "negative_local_styles": [], "duration_ms": rise, "lines": []},
            {"section_name": "Hit and tail", "positive_local_styles": ["big hit on the downbeat", "short tail", "resolves"],
             "negative_local_styles": [], "duration_ms": total - rise, "lines": []},
        ],
    }


def sting(description: str, *, seconds: float = 8.0, allow_cloud: bool = False, out_dir: Path | str | None = None,
          name: str = "sting", dry_run: bool = False, provider: StingProvider | None = None) -> StingResult:
    if not description.strip():
        raise LabError("describe the show (genre, mood, one or two instruments)")
    if not 2.0 <= seconds <= 30.0:
        raise LabError("a sting is 2–30 seconds")
    plan = build_plan(description, seconds)
    res = StingResult(description, seconds, plan)
    if dry_run:
        return res
    if not allow_cloud:
        raise LabError("composing is billed by ElevenLabs — allow cloud processing for this run")
    blob = asyncio.run((provider or ElevenLabsSting()).compose(plan))
    if not blob:
        raise LabError("the music service returned no audio")
    dest = Path(out_dir) if out_dir else Path.cwd()
    with tempfile.TemporaryDirectory(prefix="navig-sting-") as td:
        raw = Path(td) / "raw.bin"
        raw.write_bytes(blob)
        x, sr = load(raw, sr=48000)
        n = int(round(seconds * sr))
        if x.shape[1] < n:
            import numpy as np

            x = np.pad(x, ((0, 0), (0, n - x.shape[1])))
        cut = save(x[:, :n], sr, Path(td) / "cut.wav", codec="pcm_f32le")
        dst = out_name(dest / f"{name}.wav", None, "sting")
        from navig_audio.mastering.master import to_loudness

        lev = Path(td) / "lev.wav"
        to_loudness(cut, lev, lufs=TARGET_LUFS, tp=-1.0)
        ffmpeg("-i", str(lev), "-af", f"afade=t=out:st={seconds - FADE_S:.3f}:d={FADE_S},atrim=end_sample={n}",
               "-c:a", "pcm_s24le", str(dst), what="finishing the sting")
    from navig_audio.enhance.analysis import probe

    res.output, res.measured_s = str(dst), round(float(probe(dst)["duration_s"]), 3)
    (dst.parent / (dst.name + ".json")).write_text(json.dumps(res.to_dict(), indent=2), encoding="utf-8")
    return res
