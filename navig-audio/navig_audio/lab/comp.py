"""Take comping: score every take of a part line by line and join the best into one.

The takes are aligned to the first one (cross-correlation of their level envelopes), then
cut into bars of the beat (with ``beat``) or into phrases at the gaps all takes share. Each phrase of each take is scored:

* timing — how far the take sits from the other takes' consensus in that phrase (a late or
  rushed delivery), measured by envelope cross-correlation;
* noise — the quiet frames inside the phrase versus its words;
* clipping — runs of full-scale samples;
* pitch — how steadily the voice holds its notes (YIN), weighted low because rap is spoken.

The best take wins each phrase; phrases join with 20 ms crossfades inside the gaps.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from navig_audio.lab.common import LabError, frame_db, load, out_name, phrases_of, save, to_mono

FRAME_S = 0.01
WEIGHTS = {"timing": 0.4, "noise": 0.3, "clipping": 0.2, "pitch": 0.1}


@dataclass
class Phrase:
    start: float
    end: float
    scores: list[dict[str, float]]
    chosen: int


@dataclass
class CompResult:
    takes: list[str]
    offsets_s: list[float]
    phrases: list[Phrase]
    output: str | None = None
    bpm: float | None = None
    wins: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _align(ref: np.ndarray, other: np.ndarray, sr: int, max_shift_s: float = 2.0) -> int:
    """Samples to shift ``other`` so it lines up with ``ref`` (envelope cross-correlation)."""
    a, b = frame_db(ref, sr, FRAME_S), frame_db(other, sr, FRAME_S)
    a, b = np.maximum(a, -60) + 60, np.maximum(b, -60) + 60
    m = int(max_shift_s / FRAME_S)
    best, best_lag = -np.inf, 0
    for lag in range(-m, m + 1):
        if lag >= 0:
            x, y = a[lag:], b[: len(b) - lag] if lag else b
        else:
            x, y = a[: len(a) + lag], b[-lag:]
        n = min(len(x), len(y))
        if n < 10:
            continue
        c = float(np.dot(x[:n] - x[:n].mean(), y[:n] - y[:n].mean()))
        if c > best:
            best, best_lag = c, lag
    return int(best_lag * FRAME_S * sr)


def _lag_s(env: np.ndarray, ref: np.ndarray, max_lag: int = 15) -> float:
    """Lag (s) of ``env`` against ``ref`` — 10 ms frames, ±150 ms."""
    best, best_lag = -np.inf, 0
    for lag in range(-max_lag, max_lag + 1):
        a = env[max(0, lag): len(env) + min(0, lag)]
        b = ref[max(0, -lag): len(ref) + min(0, -lag)]
        k = min(len(a), len(b))
        if k < 5:
            continue
        c = float(np.dot(a[:k] - a[:k].mean(), b[:k] - b[:k].mean()))
        if c > best:
            best, best_lag = c, lag
    return best_lag * FRAME_S


def score_phrase(seg: np.ndarray, sr: int, *, consensus: np.ndarray | None) -> dict[str, float]:
    """Timing against the takes' consensus, noise inside the phrase, clipping, pitch steadiness."""
    from navig_audio.lab.pitch import steadiness_cents

    lv = frame_db(seg, sr, FRAME_S)
    if consensus is not None and lv.size > 5:
        env = np.maximum(lv, -60) + 60
        timing = float(np.clip(1 - abs(_lag_s(env, consensus)) / 0.12, 0, 1))
    else:
        timing = 0.5
    snr = float(np.percentile(lv, 90) - np.percentile(lv, 10)) if lv.size > 5 else 0.0
    noise = float(np.clip((snr - 10) / 40, 0, 1))  # the gaps inside the phrase vs its words
    clips = int(np.sum(np.abs(seg) > 0.99))
    clipping = float(np.clip(1 - clips / 20, 0, 1))
    st = steadiness_cents(seg, sr)
    pitch = 0.5 if st is None else float(np.clip(1 - st / 60, 0, 1))
    parts = {"timing": timing, "noise": noise, "clipping": clipping, "pitch": pitch}
    parts["total"] = round(sum(WEIGHTS[k] * v for k, v in parts.items()), 3)
    return {k: round(v, 3) for k, v in parts.items()}


def comp(takes: list[Path | str], *, beat: Path | str | None = None, bpm: float | None = None,
         out_dir: Path | str | None = None) -> CompResult:
    if len(takes) < 2:
        raise LabError("give at least two takes of the same part")
    loaded = [load(t) for t in takes]
    sr = loaded[0][1]
    ch = loaded[0][0].shape[0]
    xs = []
    for (x, r), t in zip(loaded, takes):
        if r != sr:
            x, _ = load(t, sr=sr)
        if x.shape[0] != ch:
            x = np.repeat(to_mono(x)[None], ch, 0)
        xs.append(x)
    ref = to_mono(xs[0])
    offsets = [0]
    for x in xs[1:]:
        offsets.append(_align(ref, to_mono(x), sr))
    n = xs[0].shape[1]
    aligned = []
    for x, off in zip(xs, offsets):
        y = np.zeros((ch, n), np.float32)
        if off >= 0:
            m = min(n - off, x.shape[1])
            y[:, off:off + m] = x[:, :m]
        else:
            m = min(n, x.shape[1] + off)
            y[:, :m] = x[:, -off:-off + m]
        aligned.append(y)
    downbeats: list[float] = []
    if beat is not None:
        from navig_generate.media.beats import BeatError, detect

        try:
            grid = detect(Path(beat), per_bar=4, bpm=bpm)
        except BeatError as exc:
            raise LabError(f"could not read the beat's tempo: {exc}") from exc
        bpm, downbeats = bpm or grid.bpm, list(grid.downbeats)
    # Phrases from ALL takes together: a late or early take still has its whole phrase inside the window.
    union = np.sqrt(np.mean([to_mono(y) ** 2 for y in aligned], axis=0))
    if downbeats and bpm:
        # On a beat, a line lives in its bar: compare whole bars, so a late take is judged on the
        # bar it was late in instead of being merged with the next line.
        bar_s = 4 * 60.0 / bpm
        starts = list(downbeats)
        while starts[-1] + bar_s < n / sr:
            starts.append(starts[-1] + bar_s)
        loud = phrases_of(union, sr)
        phrases = [(a, min(a + bar_s, n / sr)) for a in starts
                   if any(pa < a + bar_s and pb > a for pa, pb in loud)]
    else:
        phrases = phrases_of(union, sr)
    if not phrases:
        raise LabError("no phrases found in the first take")
    result_phr: list[Phrase] = []
    for a, b in phrases:
        ia, ib = int(a * sr), int(b * sr)
        segs = [to_mono(y[:, ia:ib]) for y in aligned]
        envs = [np.maximum(frame_db(sg, sr, FRAME_S), -60) + 60 for sg in segs]
        k = min(len(e) for e in envs)
        consensus = np.median(np.vstack([e[:k] for e in envs]), axis=0) if k > 5 else None
        scores = [score_phrase(sg, sr, consensus=consensus) for sg in segs]
        result_phr.append(Phrase(round(a, 3), round(b, 3), scores, int(np.argmax([s["total"] for s in scores]))))
    # Assemble: each phrase from its winner; boundaries sit in the gaps between phrases.
    cuts = [0] + [int(((p.end + q.start) / 2) * sr) for p, q in zip(result_phr, result_phr[1:])] + [n]
    xf = int(0.02 * sr)
    out = np.zeros((ch, n), np.float32)
    for k, p in enumerate(result_phr):
        a, b = cuts[k], cuts[k + 1]
        lo, hi = max(0, a - xf), min(n, b + xf)
        w = np.ones(hi - lo, np.float32)
        if a > 0:
            w[: a - lo + xf] = np.linspace(0, 1, a - lo + xf)[: len(w)]
        if b < n:
            w[-(hi - b + xf):] = np.minimum(w[-(hi - b + xf):], np.linspace(1, 0, hi - b + xf))
        out[:, lo:hi] += aligned[p.chosen][:, lo:hi] * w
    dst = out_name(Path(takes[0]), out_dir, "comp")
    save(out, sr, dst)
    wins = {Path(t).name: sum(p.chosen == i for p in result_phr) for i, t in enumerate(takes)}
    res = CompResult([str(t) for t in takes], [round(o / sr, 3) for o in offsets], result_phr, str(dst), bpm, wins)
    (dst.parent / (dst.name + ".json")).write_text(json.dumps(res.to_dict(), indent=2), encoding="utf-8")
    return res
