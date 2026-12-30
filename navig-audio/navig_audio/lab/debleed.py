"""Mic bleed removal for multi-track recordings.

When two people each have a mic, each mic also hears the other person. For every 10 ms
the loudest mic is the one being spoken into; the others are turned down by ``depth`` dB
— smoothly (5 ms attack, 200 ms hold, 150 ms release), so breaths and word ends survive.
Overlapping speech keeps both mics open: a mic within ``margin`` dB of the loudest stays up.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from navig_audio.lab.common import LabError, db, load, out_name, save, to_mono

HOP_S = 0.01


@dataclass
class TrackReport:
    source: str
    output: str
    open_pct: float
    bleed_reduction_db: float


@dataclass
class DebleedResult:
    tracks: list[TrackReport]
    mix: str

    def to_dict(self) -> dict[str, Any]:
        return {"tracks": [asdict(t) for t in self.tracks], "mix": self.mix}


def _envelope(mono: np.ndarray, sr: int) -> np.ndarray:
    hop = int(sr * HOP_S)
    n = len(mono) // hop
    fr = mono[: n * hop].reshape(n, hop).astype(np.float64)
    e = db(np.sqrt((fr ** 2).mean(1)))
    k = 3  # 30 ms smoothing: syllables, not samples
    return np.convolve(np.pad(e, (k // 2, k - 1 - k // 2), mode="edge"), np.ones(k) / k, "valid")


def _smooth_gate(open_: np.ndarray, depth_db: float) -> np.ndarray:
    hold_f, rel_f = int(0.2 / HOP_S), int(0.15 / HOP_S)
    g = np.empty(len(open_))
    level, since_open = -depth_db, 10 ** 9
    for i, o in enumerate(open_):
        if o:
            level, since_open = 0.0, 0  # fast attack (one hop ~ 5–10 ms)
        else:
            since_open += 1
            if since_open > hold_f:
                level = max(-depth_db, level - depth_db / rel_f)
        g[i] = level
    return g


def debleed(tracks: list[Path | str], *, depth_db: float = 18.0, margin_db: float = 6.0,
            out_dir: Path | str | None = None) -> DebleedResult:
    if len(tracks) < 2:
        raise LabError("give at least two mic tracks recorded at the same time")
    loaded = [load(t) for t in tracks]
    sr = loaded[0][1]
    if any(r != sr for _, r in loaded):
        raise LabError("every track must have the same sample rate")
    n = max(x.shape[1] for x, _ in loaded)
    xs = [np.pad(x, ((0, 0), (0, n - x.shape[1]))) for x, _ in loaded]
    envs = [_envelope(to_mono(x), sr) for x in xs]
    m = min(len(e) for e in envs)
    E = np.vstack([e[:m] for e in envs])
    loudest = E.max(0)
    floors = np.percentile(E, 20, axis=1)
    reports, outs = [], []
    hop = int(sr * HOP_S)
    for i, (src, x) in enumerate(zip(tracks, xs)):
        open_ = (E[i] >= loudest - margin_db) & (E[i] > floors[i] + 6)
        g_db = _smooth_gate(open_, depth_db)
        centers = (np.arange(m) + 0.5) * hop
        env = 10 ** (np.interp(np.arange(n), centers, g_db, left=g_db[0], right=g_db[-1]) / 20)
        y = x * env[None, :].astype(np.float32)
        closed = ~open_
        before = E[i][closed]
        reduction = float(np.mean(-g_db[closed])) if closed.any() and before.size else 0.0
        dst = out_name(Path(src), out_dir, "debleed")
        save(y, sr, dst)
        outs.append(y)
        reports.append(TrackReport(str(src), str(dst), round(100 * open_.mean(), 1), round(reduction, 1)))
    mix = np.sum(outs, axis=0)
    peak = np.abs(mix).max()
    if peak > 0.98:
        mix *= 0.98 / peak
    mix_dst = out_name(Path(tracks[0]), out_dir, "debleed-mix")
    save(mix, sr, mix_dst)
    return DebleedResult(reports, str(mix_dst))
