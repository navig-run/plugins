"""Episode QA: one pass/fail page before you publish.

Every check is measured from the file, never guessed:

* loudness and true peak against a delivery target (``lab.delivery``);
* clipping (runs of full-scale samples);
* long silences inside the programme (edges excluded);
* harsh "S" sounds — 20 ms frames whose 5–9 kHz share is far above the episode's own norm;
* an abrupt ending or start (sound still at full level in the last/first half second);
* the noise floor between words.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from navig_audio.lab.common import frame_db, load, mmss, to_mono

FRAME_S = 0.02
SILENCE_S = 3.0
SIBILANCE_PER_MIN_WARN = 6.0


@dataclass
class Check:
    id: str
    label: str
    status: str  # pass · warn · fail
    value: str
    detail: str = ""
    at: list[float] = field(default_factory=list)


@dataclass
class QAReport:
    source: str
    target: str
    duration_s: float
    checks: list[Check]

    @property
    def verdict(self) -> str:
        states = {c.status for c in self.checks}
        return "fail" if "fail" in states else "warn" if "warn" in states else "pass"

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "target": self.target, "duration_s": self.duration_s,
                "verdict": self.verdict, "checks": [asdict(c) for c in self.checks]}


def _runs(mask: np.ndarray, min_len: int) -> list[tuple[int, int]]:
    out, start = [], None
    for i, v in enumerate(np.append(mask, False)):
        if v and start is None:
            start = i
        elif not v and start is not None:
            if i - start >= min_len:
                out.append((start, i))
            start = None
    return out


def sibilance_events(mono: np.ndarray, sr: int) -> list[float]:
    n = int(sr * FRAME_S)
    count = len(mono) // n
    if count < 10 or sr < 20000:
        return []
    fr = mono[: count * n].reshape(count, n) * np.hanning(n)
    spec = np.abs(np.fft.rfft(fr, axis=1)) ** 2
    freqs = np.fft.rfftfreq(n, 1 / sr)
    band = spec[:, (freqs >= 5000) & (freqs <= 9000)].sum(1)
    total = spec[:, freqs >= 80].sum(1) + 1e-12
    share = band / total
    level = frame_db(mono, sr, FRAME_S)[:count]
    loud = level > np.percentile(level, 60)
    if loud.sum() < 5:
        return []
    norm, spread = np.median(share[loud]), np.std(share[loud]) + 1e-6
    harsh = loud & (share > max(0.35, norm + 3 * spread)) & (level > level.max() - 18)
    return [round(a * FRAME_S, 2) for a, _b in _runs(harsh, 2)]


def run(src: Path | str, *, target: str = "podcast") -> QAReport:
    from navig_audio.enhance.analysis import analyze
    from navig_audio.lab.delivery import TARGETS, check

    path = Path(src)
    rep = analyze(path)
    x, sr = load(path)
    mono = to_mono(x)
    dur = len(mono) / sr
    checks: list[Check] = []

    d = check(path, target)
    strict = TARGETS[target][3]
    loud_ok = d.verdict in ("pass", "peaks-over")  # the peak has its own row
    checks.append(Check("loudness", f"Loudness for {target}", "pass" if loud_ok else "fail" if strict or d.verdict == "silent"
                        else "warn", f"{d.lufs:.1f} LUFS (target {d.target_lufs:.0f})", d.advice))
    checks.append(Check("true_peak", "True peak", "pass" if d.true_peak_db <= d.ceiling_db + 0.05 else "fail",
                        f"{d.true_peak_db:+.1f} dBTP (ceiling {d.ceiling_db:+.0f})",
                        "" if d.true_peak_db <= d.ceiling_db + 0.05 else "Peaks over the ceiling distort after encoding; "
                        "navig audio delivery --fix limits them."))
    checks.append(Check("clipping", "Clipping", "pass" if rep.clip_events == 0 else "warn" if rep.clip_events < 5 else "fail",
                        f"{rep.clip_events} clipped run(s)", "Digital clipping crackles on every device; re-export from the mix."
                        if rep.clip_events else ""))

    lv = frame_db(mono, sr, FRAME_S)
    speech = np.percentile(lv, 80)
    floor = float(np.percentile(lv, 5))
    quiet = lv < max(speech - 30, floor + 6)  # dead air sits at the room's noise floor, not at -60 dB
    lead, trail = int(rep.lead_silence_s / FRAME_S), int(rep.trail_silence_s / FRAME_S)
    inner = quiet.copy()
    inner[:lead + 1] = False
    if trail:
        inner[-trail - 1:] = False
    long = _runs(inner, int(SILENCE_S / FRAME_S))
    checks.append(Check("silence", f"Silences over {SILENCE_S:.0f} s", "pass" if not long else "warn",
                        f"{len(long)} found", ", ".join(f"{mmss(a * FRAME_S)} ({(b - a) * FRAME_S:.1f} s)" for a, b in long[:6]),
                        [round(a * FRAME_S, 2) for a, _ in long]))

    sib = sibilance_events(mono, sr)
    per_min = len(sib) / max(dur / 60, 1e-6)
    checks.append(Check("sibilance", "Harsh S sounds", "pass" if per_min < SIBILANCE_PER_MIN_WARN else "warn",
                        f"{len(sib)} ({per_min:.1f}/min)", "A de-esser (preset audio-enhance/radio-vocal) softens them."
                        if per_min >= SIBILANCE_PER_MIN_WARN else "", sib[:50]))

    def edge(frames: np.ndarray) -> float:
        return float(frames.max()) if frames.size else -120.0

    end_lvl, start_lvl = edge(lv[-int(0.5 / FRAME_S):]), edge(lv[: int(0.5 / FRAME_S)])
    abrupt_end = end_lvl > speech - 10 and rep.trail_silence_s < 0.05
    abrupt_start = start_lvl > speech - 10 and rep.lead_silence_s < 0.05
    checks.append(Check("ending", "Ending", "warn" if abrupt_end else "pass",
                        "cut off at full level" if abrupt_end else "fades or ends in silence",
                        "The last half second is still at speaking level — the export may have cut the outro."
                        if abrupt_end else ""))
    checks.append(Check("start", "Start", "warn" if abrupt_start else "pass",
                        "starts at full level" if abrupt_start else "clean start"))
    nf = rep.noise_floor_db
    checks.append(Check("noise", "Noise between words", "pass" if nf is None or nf < -55 else "warn" if nf < -40 else "fail",
                        "digital silence" if nf is None else f"{nf:.0f} dBFS",
                        "Audible hiss or room noise; try navig audio enhance." if nf is not None and nf >= -55 else ""))
    return QAReport(str(path), target, round(dur, 2), checks)
