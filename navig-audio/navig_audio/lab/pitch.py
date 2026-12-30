"""Pitch (f0) tracking — a vectorised YIN in numpy, no extra dependency.

Good enough to tell two voices apart, judge whether a sung or rapped take holds its pitch,
and pick harmony intervals. Not a tuner: ±1 % on clean voice, unvoiced frames are NaN.
"""

from __future__ import annotations

import numpy as np

SR = 16000


def _resample(x: np.ndarray, sr: int, to: int = SR) -> np.ndarray:
    if sr == to:
        return x.astype(np.float64)
    n = int(round(len(x) * to / sr))
    return np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(np.float64)


def f0_track(mono: np.ndarray, sr: int, *, fmin: float = 60.0, fmax: float = 800.0, hop_s: float = 0.01,
             frame_s: float = 0.04, threshold: float = 0.15) -> tuple[np.ndarray, np.ndarray]:
    """(frame times in s, f0 in Hz with NaN where unvoiced)."""
    x = _resample(np.asarray(mono, dtype=np.float64), sr)
    n, hop = int(frame_s * SR), int(hop_s * SR)
    tau_min, tau_max = int(SR / fmax), min(int(SR / fmin), n - 1)
    if len(x) < n + tau_max:
        return np.zeros(0), np.zeros(0)
    count = 1 + (len(x) - n - tau_max) // hop
    idx = np.arange(n + tau_max)[None, :] + hop * np.arange(count)[:, None]
    fr = x[idx]
    energy = (fr[:, :n] ** 2).sum(1)
    # Difference function via FFT autocorrelation (YIN step 2, the usual approximation).
    size = 1 << int(np.ceil(np.log2(2 * (n + tau_max))))
    spec = np.fft.rfft(fr, size, axis=1)
    acf = np.fft.irfft(spec * np.conj(np.fft.rfft(fr[:, :n], size, axis=1)), size, axis=1)[:, : tau_max + 1]
    cum = np.cumsum(fr ** 2, axis=1)
    e_tau = cum[:, n - 1: n - 1 + tau_max + 1] - np.concatenate([np.zeros((count, 1)), cum[:, : tau_max]], axis=1)
    d = energy[:, None] + e_tau - 2 * acf
    d[:, 0] = 0
    cmnd = np.ones_like(d)
    running = np.cumsum(d[:, 1:], axis=1) / np.arange(1, tau_max + 1)[None, :]
    cmnd[:, 1:] = d[:, 1:] / np.maximum(running, 1e-12)
    f0 = np.full(count, np.nan)
    loud = energy > max(1e-6, np.percentile(energy, 30) * 0.5)
    for i in np.nonzero(loud)[0]:
        row = cmnd[i, tau_min:]
        below = np.nonzero(row < threshold)[0]
        if below.size == 0:
            continue
        t = below[0]
        while t + 1 < row.size and row[t + 1] < row[t]:  # walk to the local minimum
            t += 1
        tau = t + tau_min
        if 1 <= tau < tau_max:  # parabolic interpolation
            a, b, c = cmnd[i, tau - 1], cmnd[i, tau], cmnd[i, tau + 1]
            den = a - 2 * b + c
            tau = tau + (0.5 * (a - c) / den if abs(den) > 1e-12 else 0.0)
        f0[i] = SR / tau
    times = (np.arange(count) * hop + n / 2) / SR
    return times, f0


def median_f0(mono: np.ndarray, sr: int, **kw) -> float | None:
    _, f0 = f0_track(mono, sr, **kw)
    v = f0[np.isfinite(f0)]
    return float(np.median(v)) if v.size >= 5 else None


def steadiness_cents(mono: np.ndarray, sr: int) -> float | None:
    """Median absolute frame-to-frame pitch movement in cents — lower is steadier."""
    _, f0 = f0_track(mono, sr)
    v = f0[np.isfinite(f0)]
    if v.size < 6:
        return None
    return float(np.median(np.abs(np.diff(1200 * np.log2(v)))))
