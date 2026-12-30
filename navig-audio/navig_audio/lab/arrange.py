"""Arrangement variations from one beat: intro, breakdown and drop in its own key and tempo.

Everything is cut from the beat itself on its measured bar grid, so key and tempo match by
construction:

* **intro** — the first loop, filtered (low-pass opening up over the section) with the drums
  pulled back, fading in;
* **breakdown** — the loop without drums and with the bass thinned, a filtered riser into the
  last bar;
* **drop** — the full loop with an impact on the downbeat.

With split stems (``navig audio stems song.mp3 --allow-cloud``) "drums out" really removes the
drums; without them the drums are pulled back with a transient-softening band split — the
report says which. ``arrangement.wav`` strings intro → loop → breakdown → drop → outro.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from navig_audio.lab.common import LabError, ffmpeg, load, save

SECTION_BARS = 8


@dataclass
class ArrangeResult:
    source: str
    bpm: float
    bar_s: float
    method: str  # stems · band-split
    files: dict[str, str]
    sections: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _loop(x: np.ndarray, sr: int, start_s: float, bar_s: float, bars: int) -> np.ndarray:
    a, n = int(start_s * sr), int(round(bar_s * bars * sr))
    seg = x[:, a:a + n]
    if seg.shape[1] < n:  # short beat: repeat what there is
        seg = np.tile(seg, (1, int(np.ceil(n / max(seg.shape[1], 1)))))[:, :n]
    return seg


def _ff(x: np.ndarray, sr: int, af: str, td: Path, tag: str) -> np.ndarray:
    src = save(x, sr, td / f"{tag}-in.wav", codec="pcm_f32le")
    dst = td / f"{tag}-out.wav"
    ffmpeg("-i", str(src), "-af", af, "-c:a", "pcm_f32le", str(dst), what=f"shaping the {tag}")
    y, _ = load(dst)
    return y[:, : x.shape[1]] if y.shape[1] >= x.shape[1] else np.pad(y, ((0, 0), (0, x.shape[1] - y.shape[1])))


def _riser(n: int, sr: int, ch: int, seed: int = 3) -> np.ndarray:
    t = np.linspace(0, 1, n)
    noise = np.random.default_rng(seed).normal(0, 1, n)
    spec = np.fft.rfft(noise)
    f = np.fft.rfftfreq(n, 1 / sr)
    spec *= np.exp(-((f - 3000) / 2500) ** 2) + 0.3
    y = np.fft.irfft(spec, n) * (t ** 2) * 0.15 / (np.abs(noise).max() + 1e-9) * 3
    return np.repeat(y[None], ch, 0).astype(np.float32)


def _impact(sr: int, ch: int) -> np.ndarray:
    from navig_audio.lab.drums import synth

    k = synth("kick", sr) * 0.9
    tail = np.exp(-np.arange(int(1.2 * sr)) / sr * 3) * np.sin(2 * np.pi * 42 * np.arange(int(1.2 * sr)) / sr) * 0.4
    y = np.zeros(max(len(k), len(tail)), np.float32)
    y[: len(k)] += k
    y[: len(tail)] += tail
    return np.repeat(y[None], ch, 0)


def arrange(src: Path | str, *, stems: Path | str | None = None, bars: int = SECTION_BARS, out_dir: Path | str | None = None,
            bpm: float | None = None) -> ArrangeResult:
    from navig_audio.mastering.master import unique_path
    from navig_generate.media.beats import BeatError, detect

    path = Path(src)
    try:
        grid = detect(path, per_bar=4, bpm=bpm)
    except BeatError as exc:
        raise LabError(str(exc)) from exc
    if not grid.bpm or len(grid.downbeats) < 2:
        raise LabError("no steady bar grid found — is it a beat?")
    bar_s = 4 * 60.0 / grid.bpm
    start = grid.downbeats[0]
    x, sr = load(path)
    ch = x.shape[0]
    loop = _loop(x, sr, start, bar_s, bars)
    method = "band-split"
    drumless = None
    if stems:
        from navig_audio.lab.stems import list_stems

        parts = list_stems(stems)
        keep = [p for k, p in parts.items() if "drum" not in k and k not in ("vocals",)]
        if not keep:
            raise LabError("the stems folder has nothing but drums")
        mix = None
        for p in keep:
            s, _ = load(p, sr=sr)
            s = np.repeat(s.mean(0, keepdims=True), ch, 0) if s.shape[0] != ch else s
            mix = s if mix is None else mix[:, : min(mix.shape[1], s.shape[1])] + s[:, : min(mix.shape[1], s.shape[1])]
        drumless = _loop(mix, sr, start, bar_s, bars)
        method = "stems"
    n = loop.shape[1]
    with tempfile.TemporaryDirectory(prefix="navig-arrange-") as td:
        tmp = Path(td)
        if drumless is None:
            # No stems: pull the drums back — keep the tonal middle, soften transients and lows.
            drumless = _ff(loop, sr, "highpass=f=180,lowpass=f=5000,acompressor=threshold=-30dB:ratio=6:attack=1:release=80",
                           tmp, "drumless")
        dur = n / sr
        intro = _ff(drumless, sr, f"lowpass=f=900,afade=t=in:d={bar_s * 2:.3f}", tmp, "intro")
        sweep = np.linspace(0, 1, n) ** 1.5
        intro = intro * (1 - sweep * 0.5) + _ff(drumless, sr, "highpass=f=200", tmp, "intro2") * (sweep * 0.5)
        breakdown = _ff(drumless, sr, "highpass=f=140", tmp, "breakdown")
        r_n = int(bar_s * sr)
        breakdown[:, -r_n:] += _riser(r_n, sr, ch)
        drop = loop.copy()
        imp = _impact(sr, ch)
        drop[:, : imp.shape[1]] += imp[:, : n]
        outro = _ff(loop, sr, f"afade=t=out:st={dur - bar_s * 2:.3f}:d={bar_s * 2:.3f}", tmp, "outro")
        sections = {"intro": intro, "breakdown": breakdown, "drop": drop}
        folder = unique_path((Path(out_dir) if out_dir else path.parent) / f"{path.stem}.arrangement")
        folder.mkdir(parents=True)
        files = {}
        for name, y in sections.items():
            y = y * min(1.0, 0.98 / (np.abs(y).max() + 1e-9))
            files[name] = str(save(y, sr, folder / f"{name}.wav"))
        order = [("intro", intro), ("loop", loop), ("breakdown", breakdown), ("drop", drop), ("outro", outro)]
        full = np.concatenate([y for _, y in order], axis=1)
        full *= min(1.0, 0.98 / (np.abs(full).max() + 1e-9))
        files["arrangement"] = str(save(full, sr, folder / "arrangement.wav"))
    t, secs = 0.0, []
    for name, y in order:
        secs.append({"section": name, "start_s": round(t, 3), "bars": bars})
        t += y.shape[1] / sr
    res = ArrangeResult(str(path), round(grid.bpm, 2), round(bar_s, 4), method, files, secs)
    (folder / "arrangement.json").write_text(json.dumps(res.to_dict(), indent=2), encoding="utf-8")
    return res
