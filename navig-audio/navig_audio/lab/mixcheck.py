"""Mix-versus-reference check: balance, stereo width and low end against a track you admire.

Measured on both files the same way:

* tonal balance in six bands (sub · bass · low-mid · mid · presence · air), relative to each
  track's own total, so a louder master doesn't read as "more of everything";
* stereo width per band (side-to-mid energy, dB) — wide lows lose energy on mono speakers;
* low-end mono compatibility: left/right correlation below 120 Hz (below 0.5 cancels on phones);
* loudness (LUFS), loudness range and crest factor (punch).

Each gap over its tolerance becomes a concrete fix. ``mono_bass`` writes a copy with
everything under 120 Hz folded to mono (Linkwitz-Riley crossover, so the sum stays flat).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from navig_audio.lab.common import LabError, ffmpeg, load, out_name

BANDS = [("sub", 20, 60), ("bass", 60, 250), ("low-mid", 250, 1000), ("mid", 1000, 4000), ("presence", 4000, 8000),
         ("air", 8000, 18000)]
BALANCE_TOL_DB = 2.0
WIDTH_TOL_DB = 3.0
MONO_BASS_HZ = 120


@dataclass
class Measure:
    lufs: float
    lra: float
    crest_db: float
    balance_db: dict[str, float]
    width_db: dict[str, float]
    low_correlation: float | None


@dataclass
class CheckResult:
    source: str
    reference: str
    mix: Measure
    ref: Measure
    fixes: list[str] = field(default_factory=list)
    output: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _band_energy(spec: np.ndarray, freqs: np.ndarray) -> dict[str, float]:
    return {name: float(spec[(freqs >= lo) & (freqs < hi)].sum()) for name, lo, hi in BANDS}


def measure(path: Path | str) -> Measure:
    from navig_audio.mastering.loudness import measure as loud

    p = Path(path)
    x, sr = load(p, sr=44100)
    if x.shape[0] == 1:
        x = np.vstack([x, x])
    n = 8192
    frames = x[:, : x.shape[1] // n * n].reshape(2, -1, n) * np.hanning(n)
    if frames.shape[1] == 0:
        raise LabError(f"{p.name} is too short to measure")
    L, R = np.fft.rfft(frames[0], axis=1), np.fft.rfft(frames[1], axis=1)
    freqs = np.fft.rfftfreq(n, 1 / sr)
    mid, side = (np.abs((L + R) / 2) ** 2).mean(0), (np.abs((L - R) / 2) ** 2).mean(0)
    total = (np.abs(L) ** 2 + np.abs(R) ** 2).mean(0)
    be, me, se = _band_energy(total, freqs), _band_energy(mid, freqs), _band_energy(side, freqs)
    tsum = sum(be.values()) + 1e-20
    balance = {k: round(10 * np.log10(v / tsum + 1e-12), 1) for k, v in be.items()}
    # A mono file has no side signal at all; clamp at -60 dB ("mono") so it compares sanely.
    width = {k: round(float(np.clip(10 * np.log10((se[k] + 1e-20) / (me[k] + 1e-20)), -60, 20)), 1) for k in be}
    low = (freqs < MONO_BASS_HZ) & (freqs > 25)
    lr = (L[:, low] * np.conj(R[:, low])).real.sum()
    corr = float(lr / (np.sqrt((np.abs(L[:, low]) ** 2).sum() * (np.abs(R[:, low]) ** 2).sum()) + 1e-20))
    m = loud(p)
    rms = np.sqrt(np.mean(x ** 2))
    crest = float(20 * np.log10(np.abs(x).max() / (rms + 1e-12)))
    return Measure(round(m.lufs, 1), round(m.lra, 1), round(crest, 1), balance, width, round(corr, 2))


def check(src: Path | str, reference: Path | str) -> CheckResult:
    mix, ref = measure(src), measure(reference)
    fixes: list[str] = []
    for name, _lo, _hi in BANDS:
        d = mix.balance_db[name] - ref.balance_db[name]
        if abs(d) > BALANCE_TOL_DB and ref.balance_db[name] > -45:
            fixes.append(f"{name}: {abs(d):.1f} dB {'more' if d > 0 else 'less'} than the reference — "
                         f"{'cut' if d > 0 else 'boost'} around {dict((b[0], b) for b in BANDS)[name][1]}–"
                         f"{dict((b[0], b) for b in BANDS)[name][2]} Hz (navig audio match applies it)")
    for name in ("mid", "presence", "air"):
        d = mix.width_db[name] - ref.width_db[name]
        if abs(d) > WIDTH_TOL_DB:
            fixes.append(f"{name} width: {abs(d):.1f} dB {'wider' if d > 0 else 'narrower'} than the reference")
    if mix.low_correlation is not None and mix.low_correlation < -0.3:
        fixes.append(f"the low end is out of phase between left and right ({mix.low_correlation:.2f}) — in mono it "
                     "cancels and the bass disappears; flip the polarity of one side of the bass before anything else")
    elif mix.low_correlation is not None and mix.low_correlation < 0.6:
        fixes.append(f"low end below {MONO_BASS_HZ} Hz is only {mix.low_correlation:.2f} correlated — it thins out "
                     "on phones and club mono; fold it to mono (--mono-bass)")
    if mix.width_db["sub"] > ref.width_db["sub"] + WIDTH_TOL_DB:
        fixes.append("the sub is wider than the reference — keep it in the centre")
    if abs(mix.lufs - ref.lufs) > 1.0:
        fixes.append(f"loudness {mix.lufs:.1f} vs {ref.lufs:.1f} LUFS — navig audio match levels it")
    if mix.crest_db < ref.crest_db - 3:
        fixes.append(f"punch: crest {mix.crest_db:.1f} dB vs {ref.crest_db:.1f} — the mix is more squashed; ease the limiter")
    elif mix.crest_db > ref.crest_db + 4:
        fixes.append(f"punch: crest {mix.crest_db:.1f} dB vs {ref.crest_db:.1f} — peakier than the reference")
    return CheckResult(str(src), str(reference), mix, ref, fixes)


def mono_bass(src: Path | str, *, out_dir: Path | str | None = None, hz: int = MONO_BASS_HZ) -> Path:
    path = Path(src)
    dst = out_name(path, out_dir, "mono-bass")
    # 4th-order Linkwitz-Riley = two 2-pole Butterworths in series per side: low + high sum flat.
    graph = (f"[0:a]asplit=2[lo][hi];"
             f"[lo]lowpass=f={hz}:p=2,lowpass=f={hz}:p=2,pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0+0.5*c1[m];"
             f"[hi]highpass=f={hz}:p=2,highpass=f={hz}:p=2[s];[m][s]amix=inputs=2:normalize=0[o]")
    ffmpeg("-i", str(path), "-filter_complex", graph, "-map", "[o]", "-c:a", "pcm_s24le", str(dst), what="folding the bass")
    return dst
