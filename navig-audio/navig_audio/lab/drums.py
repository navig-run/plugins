"""Drum tools: find hits, swap them for your own samples, or turn tapping into a beat.

Hit detection is spectral flux on a 512-sample hop, peaks picked against a moving median.
Each hit is classed by where its energy sits in the first 50 ms: kick (< 150 Hz), snare
(150 Hz–5 kHz with a noisy tail), hat (> 5 kHz). It is reliable on drum loops and taps;
on a full mix, split the drums first (``navig audio stems``).

``replace`` places your samples at the detected times (velocity from hit strength) and can
blend with the original. ``tap_beat`` estimates the tempo from your taps, quantises them to
a 16th grid and renders a kit synthesised here (no sample files needed), plus a MIDI file.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from navig_audio.lab.common import LabError, load, out_name, save, to_mono
from navig_audio.lab.midi import GM_HAT, GM_KICK, GM_SNARE, Note, write

HOP = 512
KINDS = ("kick", "snare", "hat")
# A drum is named when its band gained this share of that band's biggest gain on the track. Kick
# clicks leak ~10 % into the mids, so the snare needs half; a hat is bright: its band must also
# gain more than 8 % of what the mids gained (a snare alone leaks ~3 % into the highs).
KICK_FIRE, SNARE_FIRE, HAT_FLOOR, HAT_OVER_MID = 0.3, 0.5, 0.1, 0.08
GM = {"kick": GM_KICK, "snare": GM_SNARE, "hat": GM_HAT}


@dataclass
class Hit:
    t: float
    kind: str
    strength: float  # 0..1 relative to the strongest hit


@dataclass
class DrumResult:
    source: str
    bpm: float | None
    hits: list[Hit]
    output: str | None = None
    midi: str | None = None
    counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "hits": [asdict(h) for h in self.hits[:2000]]}


def detect_hits(mono: np.ndarray, sr: int, *, sensitivity: float = 1.5) -> list[Hit]:
    n_fft = 1024
    if len(mono) < n_fft * 2:
        return []
    x = np.concatenate([np.zeros(n_fft), mono])  # so a hit on the very first sample has a "before"
    count = 1 + (len(x) - n_fft) // HOP
    idx = np.arange(n_fft)[None, :] + HOP * np.arange(count)[:, None]
    mag = np.abs(np.fft.rfft(x[idx] * np.hanning(n_fft), axis=1))
    freqs = np.fft.rfftfreq(n_fft, 1 / sr)
    rise = np.maximum(0, np.diff(np.log1p(mag * 50), axis=0))
    rise = np.vstack([np.zeros((1, rise.shape[1])), rise])
    flux = rise.sum(1)
    # The snare band starts at 200 Hz: a kick's pitch sweep begins around 150 Hz and would read as a snare.
    bands = {"kick": freqs < 150, "snare": (freqs >= 200) & (freqs < 5000), "hat": freqs >= 5000}
    power = mag ** 2
    band_e = {k: power[:, m].sum(1) for k, m in bands.items()}
    win = max(3, int(0.25 * sr / HOP))
    med = np.array([np.median(flux[max(0, i - win): i + win + 1]) for i in range(len(flux))])
    thresh = med * sensitivity + flux.max() * 0.08
    min_gap = int(0.06 * sr / HOP)
    peaks, last = [], -min_gap
    for i in range(1, len(flux) - 1):
        if flux[i] > thresh[i] and flux[i] >= flux[i - 1] and flux[i] >= flux[i + 1] and i - last >= min_gap:
            peaks.append(i)
            last = i
    if not peaks:
        return []
    top = max(flux[p] for p in peaks)

    def gain(k: str, p: int) -> float:  # how much energy the hit ADDED to the band (linear)
        return max(0.0, float(band_e[k][p:p + 3].max() - band_e[k][max(0, p - 3)]))

    gains = {k: [gain(k, p) for p in peaks] for k in KINDS}
    band_top = {k: max(v) + 1e-12 for k, v in gains.items()}
    env = np.abs(mono)
    hits = []
    for p in peaks:
        # Frame p's window ends at sample p*HOP of the original; the hit is inside the last hop.
        guess = p * HOP
        a, b = max(0, guess - 2 * HOP), min(len(mono), guess + HOP)
        ms = max(1, int(sr * 0.001))
        seg = env[a:b]
        if seg.size < 2 * ms:
            continue
        e = np.convolve(seg, np.ones(ms) / ms, "same")
        t = (a + int(np.argmax(np.diff(e)))) / sr
        # Several drums can strike together (a hat on the kick is the norm): every band whose own
        # onset strength is a real share of its loudest onset names a drum.
        q = peaks.index(p)
        g = {k: gains[k][q] for k in KINDS}
        kinds = []
        if g["kick"] / band_top["kick"] > KICK_FIRE:
            kinds.append("kick")
        if g["snare"] / band_top["snare"] > SNARE_FIRE:
            kinds.append("snare")
        if g["hat"] / band_top["hat"] > HAT_FLOOR and g["hat"] > HAT_OVER_MID * g["snare"]:
            kinds.append("hat")
        for kind in kinds or [max(KINDS, key=lambda k: g[k] / band_top[k])]:
            hits.append(Hit(round(t, 4), kind, round(float(flux[p] / top), 3)))
    return hits


def estimate_bpm(times: list[float], *, lo: float = 70.0, hi: float = 180.0) -> float | None:
    """Tempo from hit times: the most common gap between hits, folded into ``lo``–``hi`` BPM,
    then refined to the tempo whose grid the hits fit best."""
    t = np.unique(np.round(np.sort(np.asarray(times, dtype=float)), 2))
    if len(t) < 4:
        return None
    gaps = np.diff(t)
    gaps = gaps[gaps > 0.05]
    if gaps.size < 3:
        return None
    hist, edges = np.histogram(gaps, bins=np.arange(0.05, 2.0, 0.01))
    gap = float(edges[int(np.argmax(hist))] + 0.005)
    bpm = 60.0 / gap
    while bpm < lo:
        bpm *= 2
    while bpm > hi:
        bpm /= 2

    def fit(b: float) -> float:
        beat = 60.0 / b / 2  # 8ths: hits on the off-beat are common
        err = np.abs((t - t[0]) / beat - np.round((t - t[0]) / beat))
        return float(np.mean(np.exp(-(err ** 2) / 0.01)))

    cands = np.arange(bpm - 3, bpm + 3.01, 0.1)
    return round(float(cands[int(np.argmax([fit(b) for b in cands]))]), 1)


# ── synthesised kit ──────────────────────────────────────────────────


def synth(kind: str, sr: int, *, velocity: float = 1.0, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    if kind == "kick":
        n = int(0.45 * sr)
        t = np.arange(n) / sr
        f = 45 + 110 * np.exp(-t * 28)
        x = np.sin(2 * np.pi * np.cumsum(f) / sr) * np.exp(-t * 7)
        x[: int(0.003 * sr)] += rng.normal(0, 0.3, int(0.003 * sr))
    elif kind == "snare":
        n = int(0.3 * sr)
        t = np.arange(n) / sr
        tone = np.sin(2 * np.pi * 190 * t) * np.exp(-t * 25)
        raw = rng.normal(0, 1, n)
        spec = np.fft.rfft(raw)
        f = np.fft.rfftfreq(n, 1 / sr)
        spec *= (f > 150) / (1 + (f / 5000) ** 4)  # a snare's rattle lives in 150 Hz-5 kHz
        noise = np.fft.irfft(spec, n) * np.exp(-t * 16)
        x = 0.5 * tone + 0.6 * noise
    elif kind == "hat":
        n = int(0.09 * sr)
        t = np.arange(n) / sr
        noise = rng.normal(0, 1, n)
        x = np.diff(np.concatenate([[0], noise])) * np.exp(-t * 60)
    else:
        raise LabError(f"unknown drum {kind!r}")
    fade = min(len(x), int(0.02 * sr))
    x[-fade:] *= np.linspace(1, 0, fade)  # a cut-off tail is a click, and a click reads as a hit
    return (0.8 * velocity * x / (np.abs(x).max() + 1e-9)).astype(np.float32)


def _place(n: int, hits: list[Hit], samples: dict[str, np.ndarray], sr: int, ch: int) -> np.ndarray:
    out = np.zeros((ch, n), np.float32)
    for h in hits:
        s = samples.get(h.kind)
        if s is None:
            continue
        a = int(h.t * sr)
        if a >= n:
            continue
        seg = s[:, : n - a] if s.ndim == 2 else np.tile(s[: n - a], (ch, 1))
        out[:, a: a + seg.shape[1]] += seg * (0.35 + 0.65 * h.strength)
    return out


def replace(src: Path | str, *, kick: Path | str | None = None, snare: Path | str | None = None, hat: Path | str | None = None,
            blend: float = 0.0, out_dir: Path | str | None = None, sensitivity: float = 1.5) -> DrumResult:
    """Swap detected hits for your samples. ``blend`` keeps that much of the original (0..1)."""
    path = Path(src)
    x, sr = load(path)
    hits = detect_hits(to_mono(x), sr, sensitivity=sensitivity)
    if not hits:
        raise LabError("no drum hits found")
    given = {"kick": kick, "snare": snare, "hat": hat}
    if not any(given.values()):
        raise LabError("give at least one replacement sample (--kick, --snare or --hat)")
    samples = {}
    for kind, p in given.items():
        if p:
            s, _ = load(p, sr=sr)
            samples[kind] = (s if s.shape[0] == x.shape[0] else np.repeat(to_mono(s)[None], x.shape[0], 0))
    new = _place(x.shape[1], [h for h in hits if h.kind in samples], samples, sr, x.shape[0])
    if not 0.0 <= blend <= 1.0:
        raise LabError("blend is 0 (replace) to 1 (keep all of the original)")
    y = new + blend * x
    peak = np.abs(y).max()
    if peak > 0.98:
        y *= 0.98 / peak
    dst = out_name(path, out_dir, "drums")
    save(y, sr, dst)
    times = [h.t for h in hits]
    try:  # the shared beat tracker reads a whole loop better than hit gaps do
        from navig_generate.media.beats import detect

        bpm = round(float(detect(path).bpm), 1) or estimate_bpm(times)
    except Exception:  # noqa: BLE001 — no tracker or no steady beat: fall back to the hit gaps
        bpm = estimate_bpm(times)
    midi = write(dst.with_suffix(".mid"), [Note(h.t, 0.1, GM[h.kind], int(40 + 87 * h.strength), 9) for h in hits],
                 bpm=bpm or 120.0, name=path.stem)
    return DrumResult(str(path), bpm, hits, str(dst), str(midi), {k: sum(h.kind == k for h in hits) for k in KINDS})


def tap_beat(src: Path | str, *, bars: int = 4, bpm: float | None = None, out_dir: Path | str | None = None,
             swing: float = 0.0) -> DrumResult:
    """Taps or beatbox → tempo → a quantised 16th-note pattern → a rendered kit + MIDI.

    Low taps become kicks, bright taps hats, the rest snares; ``bars`` bars are rendered by
    looping the quantised first bar's pattern (or the whole tapped phrase if it is longer).
    """
    path = Path(src)
    x, sr = load(path, mono=True)
    hits = detect_hits(x[0], sr)
    if len(hits) < 3:
        raise LabError("tap at least three times")
    tempo = bpm or estimate_bpm([h.t for h in hits])
    if not tempo:
        raise LabError("could not find a steady tempo in the taps")
    sixteenth = 60.0 / tempo / 4
    t0 = hits[0].t
    steps: dict[int, Hit] = {}
    for h in hits:
        k = int(round((h.t - t0) / sixteenth))
        if k not in steps or h.strength > steps[k].strength:
            steps[k] = h
    unit = 16 * int(np.ceil((max(steps) + 1) / 16))  # the tapped phrase, rounded up to whole bars
    reps = max(1, int(np.ceil(bars * 16 / unit)))
    pattern = []
    for r in range(reps):
        for k, h in sorted(steps.items()):
            step = r * unit + k
            swing_s = swing * sixteenth * 0.5 if step % 2 else 0.0
            pattern.append(Hit(round(step * sixteenth + swing_s, 4), h.kind, h.strength))
    total_s = reps * unit * sixteenth
    n = int(total_s * sr) + int(0.5 * sr)
    kit = {k: synth(k, sr)[None] for k in KINDS}
    y = _place(n, pattern, kit, sr, 1)
    y *= 0.9 / (np.abs(y).max() + 1e-9)
    dst = out_name(path, out_dir, "beat")
    save(y, sr, dst)
    midi = write(dst.with_suffix(".mid"), [Note(p.t, sixteenth * 0.9, GM[p.kind], int(50 + 77 * p.strength), 9) for p in pattern],
                 bpm=tempo, name=path.stem)
    return DrumResult(str(path), round(tempo, 1), pattern, str(dst), str(midi), {k: sum(h.kind == k for h in pattern) for k in KINDS})
