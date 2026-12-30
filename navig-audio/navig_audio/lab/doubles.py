"""Doubles and harmonies: stack copies of a lead vocal without the phasey sound.

Each double is the lead detuned a few cents (formants kept, so it stays the same singer),
delayed 15–35 ms, high-passed and panned. Doubles of one take comb-filter when summed to mono;
after building the stack the mono sum is compared with the lead's spectrum, and the delays
are re-drawn (up to four tries) until the comb ripple stays under ``max_ripple_db``.
Harmony is a fixed interval (a third — major or minor from the detected key — a fourth,
fifth or octave); it is not note-by-note scale-aware, and the report says so.
"""

from __future__ import annotations

import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from navig_audio.lab.common import LabError, ffmpeg, load, out_name, save, to_mono

INTERVALS = {"fourth": 5, "fifth": 7, "octave": 12, "octave-down": -12}


@dataclass
class DoublesResult:
    source: str
    output: str
    doubles_only: str
    voices: list[dict[str, float]]
    ripple_db: float
    harmony_semitones: int | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _shift(x: np.ndarray, sr: int, cents: float, td: Path, tag: str) -> np.ndarray:
    src = save(x, sr, td / f"{tag}-in.wav", codec="pcm_f32le")
    dst = td / f"{tag}-out.wav"
    ffmpeg("-i", str(src), "-af", f"rubberband=pitch={2 ** (cents / 1200):.6f}:formant=preserved",
           "-c:a", "pcm_f32le", str(dst), what="detuning")
    y, _ = load(dst)
    return y


def ripple_db(lead: np.ndarray, mono_sum: np.ndarray, sr: int) -> float:
    """How far the mono sum's tonal balance departs from the lead's, in third-octave bands, 200 Hz–8 kHz.

    Third-octave because that is roughly what the ear resolves: a 15–35 ms double combs every
    30–60 Hz, far finer than a band, and averages out; a short delay (< 5 ms) or a polarity
    problem carves whole bands and shows up here — that is the "phasey" sound.
    """
    n = 1 << int(np.ceil(np.log2(min(len(lead), sr * 4))))

    def power(v: np.ndarray) -> np.ndarray:
        frames = v[: len(v) // n * n].reshape(-1, n) * np.hanning(n) if len(v) >= n else np.pad(v, (0, n - len(v)))[None]
        return (np.abs(np.fft.rfft(frames, axis=1)) ** 2).mean(0)

    f = np.fft.rfftfreq(n, 1 / sr)
    centers = 1000 * 2 ** (np.arange(-7, 10) / 3)  # 200 Hz … 8 kHz
    pl, ps = power(lead), power(mono_sum)
    diffs = []
    for c in centers:
        band = (f >= c / 2 ** (1 / 6)) & (f < c * 2 ** (1 / 6))
        if band.any() and pl[band].sum() > 0:
            diffs.append(10 * np.log10((ps[band].sum() + 1e-20) / (pl[band].sum() + 1e-20)))
    if not diffs:
        return 0.0
    d = np.array(diffs) - np.median(diffs)  # level differences are not ripple
    return float(np.mean(np.abs(d)))


def doubles(src: Path | str, *, voices: int = 2, harmony: str | None = None, max_ripple_db: float = 1.5,
            seed: int = 7, out_dir: Path | str | None = None) -> DoublesResult:
    if not 1 <= voices <= 6:
        raise LabError("1–6 doubles")
    path = Path(src)
    x, sr = load(path)
    lead = to_mono(x)
    rng = np.random.default_rng(seed)
    notes: list[str] = []
    semis = None
    if harmony:
        if harmony == "third":
            from navig_generate.media.tonality import profile

            try:
                mode = profile(path).key.mode
            except Exception:  # noqa: BLE001 — unknown key: a minor third is the safer guess on a vocal
                mode = "minor"
            semis = 4 if mode == "major" else 3
            notes.append(f"harmony: a {'major' if semis == 4 else 'minor'} third above, held for the whole take "
                         "(not adjusted note by note)")
        elif harmony in INTERVALS:
            semis = INTERVALS[harmony]
        else:
            raise LabError(f"harmony is one of: third, {', '.join(INTERVALS)}")
    with tempfile.TemporaryDirectory(prefix="navig-doubles-") as td:
        tmp = Path(td)
        detuned = []
        for v in range(voices):
            cents = (8 + rng.random() * 6) * (1 if v % 2 == 0 else -1)
            if semis is not None and v == 0:
                cents += semis * 100
            detuned.append((cents, _shift(lead[None], sr, cents, tmp, f"v{v}")[0]))
        best = None
        for _attempt in range(4):
            delays = [0.015 + rng.random() * 0.02 for _ in detuned]
            stack, layers = [], []
            for (cents, y), dly in zip(detuned, delays):
                d = int(dly * sr)
                yy = np.concatenate([np.zeros(d, np.float32), y])[: len(lead)]
                yy = np.pad(yy, (0, len(lead) - len(yy)))
                layers.append(yy * 10 ** (-6 / 20))
            mono_sum = lead + sum(layers)
            r = ripple_db(lead, mono_sum, sr)
            if best is None or r < best[0]:
                best = (r, delays, layers)
            if r <= max_ripple_db:
                break
        r, delays, layers = best
        if r > max_ripple_db:
            notes.append(f"mono comb ripple {r:.1f} dB is above {max_ripple_db} dB — check the stack in mono")
        pans = [(-0.7 if i % 2 == 0 else 0.7) * (1 - 0.15 * (i // 2)) for i in range(len(layers))]
        dl = sum(layer * (1 - pan) / 2 for layer, pan in zip(layers, pans))
        dr = sum(layer * (1 + pan) / 2 for layer, pan in zip(layers, pans))
        left, right = lead * 0.85 + dl, lead * 0.85 + dr
        stack = np.vstack([left, right])
        peak = np.abs(stack).max()
        if peak > 0.98:
            stack *= 0.98 / peak
        raw = save(stack, sr, tmp / "stack.wav", codec="pcm_f32le")
        draw = save(np.vstack([dl, dr]), sr, tmp / "d.wav", codec="pcm_f32le")
        dst = out_name(path, out_dir, "doubled")
        dd = out_name(path, out_dir, "doubles-only")
        hp = "highpass=f=150,lowpass=f=9000"
        ffmpeg("-i", str(raw), "-c:a", "pcm_s24le", str(dst), what="writing the stack")
        ffmpeg("-i", str(draw), "-af", hp, "-c:a", "pcm_s24le", str(dd), what="writing the doubles")
    vo = [{"cents": round(c, 1), "delay_ms": round(d * 1000, 1), "pan": round(p, 2)} for (c, _), d, p in zip(detuned, delays, pans)]
    return DoublesResult(str(path), str(dst), str(dd), vo, round(r, 2), semis, notes)
