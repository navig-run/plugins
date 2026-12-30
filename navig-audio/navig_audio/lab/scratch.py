"""Scratch vocals from lyrics: hear a hook on the beat before anyone records it.

* **spoken** (default) — reuses ``navig audio beat demo``: one lyric line per bar on the
  beat's measured bar grid, spoken by an ElevenLabs voice, the beat ducked under it. This
  module only turns a plain lyrics file into the demo sheet and voices it expects.
* **sung** (``sing=True``) — ElevenLabs composes the hook *with sung lyrics* at the beat's
  tempo and key, the vocal is split out (stem separation) and laid on the beat from the
  chosen bar. Billed twice (compose + split), so ``dry_run`` shows the plan first.

Both are guides, tagged ``GUIDE — NOT FOR RELEASE``, and never clone anyone.
"""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from navig_audio.lab.common import LabError, load, out_name, save

DEFAULT_VOICE = "pNInz6obpgDQGcFmaJgB"  # ElevenLabs stock "Adam" — a stock voice, nobody cloned


@dataclass
class ScratchResult:
    beat: str
    mode: str  # spoken · sung
    bpm: float
    key: str
    lines: list[str]
    plan: dict[str, Any] = field(default_factory=dict)
    output: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "tag": "GUIDE — NOT FOR RELEASE", "generated": True}


class SingProvider(Protocol):
    async def compose(self, plan: dict[str, Any]) -> bytes: ...
    async def stems(self, src: Path, *, six: bool) -> bytes: ...


class ElevenLabsSing:
    async def compose(self, plan: dict[str, Any]) -> bytes:
        from navig_audio.lab.score import ElevenLabsScore

        return await ElevenLabsScore().compose(plan)

    async def stems(self, src: Path, *, six: bool) -> bytes:
        from navig_audio.regenerate.core import ElevenLabsProvider

        return await ElevenLabsProvider().stems(src, six=six)


def read_lyrics(path: Path | str) -> list[str]:
    lines = [ln.strip() for ln in Path(path).read_text(encoding="utf-8").splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith(("#", "["))]
    if not lines:
        raise LabError("the lyrics file has no lines")
    return lines[:16]


def demo_sheet(lines: list[str], *, start_bar: int = 5, bars_per_line: int = 1, voice_id: str = DEFAULT_VOICE,
               language: str = "en") -> tuple[dict[str, Any], dict[str, Any]]:
    """The (sheet, voices) dicts ``navig audio beat demo`` reads, from plain lyric lines."""
    sheet = {"language": language, "start_bar": start_bar, "bars_per_line": bars_per_line, "lead_in_bars": 2,
             "fit_to_bar": True, "voice": "mc", "lines": [{"text": ln} for ln in lines]}
    voices = {"voices": {"mc": {"voice_id": voice_id, "label": "scratch MC", "fx": ["room"]}}}
    return sheet, voices


def sing_plan(lines: list[str], bpm: float, key: str, *, bars_per_line: int = 2) -> dict[str, Any]:
    bar_ms = int(round(4 * 60000 / bpm))
    per = max(1, min(4, 4 // max(1, bars_per_line))) or 1
    sections, chunk = [], []
    for i, ln in enumerate(lines, 1):
        chunk.append(ln)
        if len(chunk) == per or i == len(lines):
            ms = max(3000, bar_ms * bars_per_line * len(chunk))
            sections.append({"section_name": f"Hook part {len(sections) + 1}", "positive_local_styles": ["sung hook", "clear lead vocal"],
                             "negative_local_styles": [], "duration_ms": ms, "lines": chunk})
            chunk = []
    total = sum(s["duration_ms"] for s in sections)
    if total < 10000:
        sections[-1]["duration_ms"] += 10000 - total
    return {"positive_global_styles": [f"{bpm:g} bpm", key, "hip hop hook", "sung", "dry lead vocal"],
            "negative_global_styles": ["choir", "heavy reverb"], "sections": sections}


def sing(beat: Path | str, lyrics: list[str], *, start_bar: int = 5, allow_cloud: bool = False, dry_run: bool = False,
         out_dir: Path | str | None = None, provider: SingProvider | None = None, bpm: float | None = None) -> ScratchResult:
    from navig_generate.media.beats import BeatError, detect
    from navig_generate.media.tonality import profile

    path = Path(beat)
    try:
        prof = profile(path, bpm=bpm)
        grid = detect(path, per_bar=4, bpm=bpm or prof.bpm)
    except BeatError as exc:
        raise LabError(str(exc)) from exc
    key = f"{prof.key.tonic} {prof.key.mode}"
    plan = sing_plan(lyrics, prof.bpm, key)
    res = ScratchResult(str(path), "sung", round(prof.bpm, 2), key, lyrics, plan)
    if dry_run:
        return res
    if not allow_cloud:
        raise LabError("a sung guide is composed and split by ElevenLabs (billed twice) — allow cloud processing")
    prov = provider or ElevenLabsSing()
    x, sr = load(path)
    with tempfile.TemporaryDirectory(prefix="navig-sing-") as td:
        tmp = Path(td)
        song = tmp / "song.bin"
        song.write_bytes(asyncio.run(prov.compose(plan)))
        blob = asyncio.run(prov.stems(song, six=False))
        vocal = None
        try:
            with zipfile.ZipFile(io.BytesIO(blob)) as z:
                for name in z.namelist():
                    if "vocal" in Path(name).stem.lower():
                        (tmp / "vocal.bin").write_bytes(z.read(name))
                        vocal = tmp / "vocal.bin"
        except zipfile.BadZipFile as exc:
            raise LabError("the stem split did not return a zip") from exc
        if vocal is None:
            raise LabError("the composed hook came back without a vocal")
        v, _ = load(vocal, sr=sr)
    v = v if v.shape[0] == x.shape[0] else np.repeat(v.mean(0, keepdims=True), x.shape[0], 0)
    downs = grid.downbeats
    at = downs[min(len(downs) - 1, max(0, start_bar - 1))] if downs else 0.0
    a = int(at * sr)
    n = max(x.shape[1], a + v.shape[1])
    out = np.zeros((x.shape[0], n), np.float32)
    out[:, : x.shape[1]] += x * 10 ** (-6 / 20)  # the beat sits under the guide
    out[:, a:a + v.shape[1]] += v
    out *= min(1.0, 0.98 / (np.abs(out).max() + 1e-9))
    dst = out_name(path, out_dir, "sung-guide")
    save(out, sr, dst)
    res.output = str(dst)
    (dst.parent / (dst.name + ".json")).write_text(json.dumps(res.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    return res
