"""Loop chopper: find the bars in a record, the loop that repeats, and slice it for a sampler.

The beat grid (``navig_generate.media.beats``) gives the bars. Each bar gets a chroma +
energy fingerprint; the loop is the 1/2/4/8-bar span whose next occurrence matches it best.
Every bar is exported as its own WAV, the loop as ``loop.wav``, and a MIDI file plays the
slices in their original order (slice *n* on note 36+*n*) so a sampler pad bank rebuilds
the record exactly.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from navig_audio.lab.common import LabError, load, save, to_mono
from navig_audio.lab.midi import Note, write

BASE_NOTE = 36
MAX_SLICES = 64


@dataclass
class ChopResult:
    source: str
    bpm: float
    bars: int
    folder: str
    slices: list[str]
    loop_bars: int
    loop_start_bar: int
    loop_similarity: float
    midi: str
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _bar_prints(mono: np.ndarray, sr: int, bars: list[tuple[float, float]]) -> np.ndarray:
    out = []
    for a, b in bars:
        seg = mono[int(a * sr): int(b * sr)]
        n = 4096
        if len(seg) < n:
            out.append(np.zeros(13))
            continue
        frames = seg[: len(seg) // n * n].reshape(-1, n) * np.hanning(n)
        spec = (np.abs(np.fft.rfft(frames, axis=1)) ** 2).mean(0)
        freqs = np.fft.rfftfreq(n, 1 / sr)
        chroma = np.zeros(12)
        ok = (freqs > 60) & (freqs < 4000)
        pcs = np.round(12 * np.log2(freqs[ok] / 440.0)).astype(int) % 12
        np.add.at(chroma, (pcs + 9) % 12, np.sqrt(spec[ok]))
        chroma /= chroma.max() + 1e-12
        energy = np.log10(np.mean(seg ** 2) + 1e-12)
        out.append(np.concatenate([chroma, [energy / 4]]))
    return np.vstack(out)


def find_loop(prints: np.ndarray) -> tuple[int, int, float]:
    """(start bar, length in bars, similarity 0..1) of the best-repeating span."""
    nb = len(prints)
    best = (0, min(4, nb), 0.0)
    norm = prints / (np.linalg.norm(prints, axis=1, keepdims=True) + 1e-12)
    for length in (8, 4, 2, 1):
        if 2 * length > nb:
            continue
        for s in range(0, nb - 2 * length + 1):
            a, b = norm[s:s + length], norm[s + length:s + 2 * length]
            sim = float(np.mean(np.sum(a * b, axis=1)))
            # Prefer longer loops: a 4-bar loop that repeats is a better chop than a 1-bar one.
            if sim + 0.01 * length > best[2] + 0.01 * best[1]:
                best = (s, length, sim)
    return best


def chop(src: Path | str, *, out_dir: Path | str | None = None, bpm: float | None = None) -> ChopResult:
    from navig_audio.mastering.master import unique_path
    from navig_generate.media.beats import BeatError, detect

    path = Path(src)
    try:
        grid = detect(path, per_bar=4, bpm=bpm)
    except BeatError as exc:
        raise LabError(str(exc)) from exc
    downs = list(grid.downbeats)
    if len(downs) < 3:
        raise LabError("fewer than two whole bars found — is it music with a beat?")
    x, sr = load(path)
    total = x.shape[1] / sr
    bars = [(a, b) for a, b in zip(downs, downs[1:] + [min(total, downs[-1] + (downs[-1] - downs[-2]))]) if b - a > 0.2]
    notes = []
    if len(bars) > MAX_SLICES:
        notes.append(f"only the first {MAX_SLICES} bars are sliced")
        bars = bars[:MAX_SLICES]
    folder = unique_path((Path(out_dir) if out_dir else path.parent) / f"{path.stem}.chops")
    folder.mkdir(parents=True)
    slices = []
    for i, (a, b) in enumerate(bars, 1):
        slices.append(str(save(x[:, int(a * sr): int(b * sr)], sr, folder / f"bar-{i:03d}.wav")))
    s, length, sim = find_loop(_bar_prints(to_mono(x), sr, bars))
    la, lb = bars[s][0], bars[min(len(bars), s + length) - 1][1]
    save(x[:, int(la * sr): int(lb * sr)], sr, folder / "loop.wav")
    t0 = bars[0][0]
    midi = write(folder / "slices.mid", [Note(a - t0, b - a, BASE_NOTE + i, 100) for i, (a, b) in enumerate(bars)],
                 bpm=grid.bpm, name=f"{path.stem} slices")
    res = ChopResult(str(path), round(grid.bpm, 2), len(bars), str(folder), slices, length, s + 1, round(sim, 3),
                     str(midi), notes)
    (folder / "map.json").write_text(json.dumps({**res.to_dict(), "bar_times": bars}, indent=2), encoding="utf-8")
    return res
