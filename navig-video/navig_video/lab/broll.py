"""B-roll suggestions: when the narration names something you could show, propose a shot.

The AI reads the timestamped transcript and returns moments worth a cutaway — the time, how
long, what to show and a generation prompt. Listing them is free. With ``generate`` (billed,
``allow_cloud``) each suggestion becomes a short generated clip that covers the picture for
its moment while the original sound plays on.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from navig_video.lab.common import VideoLabError, ffmpeg, out_name, probe

MAX_SUGGESTIONS = 8
SEEDANCE = "bytedance/seedance-1-lite"


@dataclass
class Suggestion:
    at: float
    seconds: float
    what: str
    prompt: str
    clip: str | None = None


@dataclass
class BrollResult:
    source: str
    suggestions: list[Suggestion]
    output: str | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "generated": any(s.clip for s in self.suggestions)}


class BrollProvider(Protocol):
    async def generate(self, prompt: str, seconds: float, aspect: str, dst: Path) -> Path: ...


class ReplicateBroll:
    async def generate(self, prompt: str, seconds: float, aspect: str, dst: Path) -> Path:
        import httpx

        from navig_generate.tools.video_generation import VideoGenerationConfig, VideoGenerator, VideoProvider

        gen = VideoGenerator(VideoGenerationConfig(provider=VideoProvider.REPLICATE, replicate_model=SEEDANCE,
                                                   save_locally=False, poll_timeout=600))
        try:
            res = await gen.generate(prompt, provider=VideoProvider.REPLICATE, save=False,
                                     extra_input={"duration": 5, "aspect_ratio": aspect, "camera_fixed": False})
        finally:
            await gen.close()
        if not res.url:
            raise VideoLabError("the video service returned no clip")
        async with httpx.AsyncClient(timeout=300) as c:
            r = await c.get(res.url)
            r.raise_for_status()
            dst.write_bytes(r.content)
        return dst


def suggest(ws: list[dict], *, count: int = 4, ask=None) -> list[Suggestion]:
    from navig_audio.lab.common import LabError, ask_ai, json_from_ai, sentences

    ask = ask or ask_ai
    lines = [f"[{s.start:.1f}] {s.text}" for s in sentences(ws)]
    if not lines:
        raise VideoLabError("no speech was recognised — nothing to illustrate")
    prompt = ("Timestamped narration, one sentence per line:\n" + "\n".join(lines)[:20000] +
              f"\n\nPick up to {count} moments where the narration names something concrete a viewer could be shown. "
              'Return JSON: [{"at": <seconds from a line>, "seconds": 2-5, "what": "<short>", '
              '"prompt": "<a cinematic shot description for a video generator, no text in frame>"}].')
    try:
        data = json_from_ai(ask(prompt, system="You are a video editor choosing b-roll. Reply with JSON only."))
    except LabError as exc:
        raise VideoLabError(str(exc)) from exc
    if not isinstance(data, list):
        raise VideoLabError("the AI did not return a list of moments")
    out: list[Suggestion] = []
    for d in data[:MAX_SUGGESTIONS]:
        try:
            s = Suggestion(round(float(d["at"]), 2), round(min(5.0, max(1.5, float(d.get("seconds", 3)))), 2),
                           str(d.get("what", "")).strip()[:80], str(d.get("prompt", "")).strip()[:500])
        except (KeyError, TypeError, ValueError):
            continue
        if s.prompt and all(abs(s.at - o.at) > 2 for o in out):
            out.append(s)
    return sorted(out, key=lambda s: s.at)


def broll(src: Path | str, *, count: int = 4, generate: bool = False, allow_cloud: bool = False,
          out_dir: Path | str | None = None, model: str = "small", word_list: list[dict] | None = None, ask=None,
          provider: BrollProvider | None = None) -> BrollResult:
    from navig_audio.lab.common import LabError, words

    path = Path(src)
    info = probe(path)
    if word_list is None:
        with tempfile.TemporaryDirectory(prefix="navig-broll-") as td:
            wav = Path(td) / "s.wav"
            ffmpeg("-i", str(path), "-vn", "-ac", "1", "-ar", "16000", str(wav), what="extracting the sound")
            try:
                word_list = words(wav, model=model)[0]
            except LabError as exc:
                raise VideoLabError(str(exc)) from exc
    sug = [s for s in suggest(word_list, count=count, ask=ask) if s.at < info.duration - 0.5]
    res = BrollResult(str(path), sug)
    if not generate:
        return res
    if not allow_cloud:
        raise VideoLabError("generating b-roll is billed by Replicate — allow cloud processing for this run")
    prov = provider or ReplicateBroll()
    aspect = "9:16" if info.height > info.width else "16:9"
    folder = out_name(path, out_dir, "broll", "")
    folder.mkdir(parents=True, exist_ok=True)
    for i, s in enumerate(sug, 1):
        s.clip = str(asyncio.run(prov.generate(s.prompt, s.seconds, aspect, folder / f"shot-{i:02d}.mp4")))
    inputs, chain, last = [], [], "0:v"
    for i, s in enumerate(sug, 1):
        inputs += ["-i", s.clip]
        chain.append(f"[{i}:v]trim=duration={s.seconds:.3f},setpts=PTS-STARTPTS+{s.at:.3f}/TB,"
                     f"scale={info.width}:{info.height}:force_original_aspect_ratio=increase,crop={info.width}:{info.height},"
                     f"setsar=1[b{i}]")
        chain.append(f"[{last}][b{i}]overlay=enable='between(t,{s.at:.3f},{s.at + s.seconds:.3f})':eof_action=pass[o{i}]")
        last = f"o{i}"
    dst = out_name(path, out_dir, "with-broll", ".mp4")
    ffmpeg("-i", str(path), *inputs, "-filter_complex", ";".join(chain), "-map", f"[{last}]", "-map", "0:a?",
           "-c:v", "libx264", "-preset", "medium", "-crf", "19", "-pix_fmt", "yuv420p", "-c:a", "copy", str(dst),
           what="laying in the b-roll")
    res.output = str(dst)
    (dst.parent / (dst.name + ".json")).write_text(
        json.dumps({**res.to_dict(), "note": "Cutaway shots are AI-generated."}, indent=2, ensure_ascii=False), encoding="utf-8")
    return res
