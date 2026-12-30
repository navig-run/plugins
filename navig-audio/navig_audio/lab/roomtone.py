"""Room tone: the sound of the room when nobody speaks, lifted from the recording itself.

Used to patch gaps so an edit doesn't drop into dead digital silence: the quietest stretch
that still has the room in it (not digital zero) is cut out, looped seamlessly and laid
under joins or in place of removed spans.
"""

from __future__ import annotations

import numpy as np

from navig_audio.lab.common import LabError, frame_db

FRAME_S = 0.02
MIN_S = 0.4


def extract(x: np.ndarray, sr: int, *, seconds: float = 1.5) -> np.ndarray:
    """The steadiest quiet stretch, ``(channels, n)``; raises when the file has none."""
    mono = x.mean(0) if x.ndim == 2 else x
    lv = frame_db(mono, sr, FRAME_S)
    if lv.size < 10:
        raise LabError("too short to find room tone")
    speech = np.percentile(lv, 85)
    alive = lv > -90  # digital silence is not room tone
    quiet = alive & (lv < speech - 25)
    best, best_len, start = None, 0, None
    for i, q in enumerate(np.append(quiet, False)):
        if q and start is None:
            start = i
        elif not q and start is not None:
            span = i - start
            if span > best_len:
                best, best_len = (start, i), span
            start = None
    if best is None or best_len * FRAME_S < MIN_S:
        raise LabError("no stretch of room tone between the words (the recording may be gated)")
    a, b = best
    pad = int(0.05 / FRAME_S)  # stay clear of the word edges around it
    a, b = a + pad, max(a + pad + 1, b - pad)
    seg = (x if x.ndim == 2 else x[None])[:, int(a * FRAME_S * sr): int(b * FRAME_S * sr)]
    return loop_to(seg, sr, seconds)


def loop_to(seg: np.ndarray, sr: int, seconds: float) -> np.ndarray:
    """Repeat ``seg`` to ``seconds`` with equal-power crossfades at every seam."""
    n_out = int(seconds * sr)
    xf = min(int(0.08 * sr), seg.shape[1] // 3)
    if seg.shape[1] <= xf * 2:
        return np.tile(seg, (1, int(np.ceil(n_out / max(seg.shape[1], 1)))))[:, :n_out]
    t = np.linspace(0, np.pi / 2, xf)
    fin, fout = np.sin(t) ** 2, np.cos(t) ** 2
    out = seg.copy()
    while out.shape[1] < n_out:
        joined = out[:, -xf:] * fout + seg[:, :xf] * fin
        out = np.concatenate([out[:, :-xf], joined, seg[:, xf:]], axis=1)
    return out[:, :n_out].astype(np.float32)
