"""Stabilise (and de-flicker) a clip — with the shake and flicker measured before and after.

Two passes of ffmpeg's vid.stab: motion is analysed, then the camera path is smoothed over
``smoothing`` frames and the picture re-framed (``optzoom`` zooms just enough to hide the
moving edges). ``deflicker`` evens out frame-to-frame brightness. Shake is measured by tracking
corners from frame to frame (the high-frequency part of the camera path, in pixels of the
source width); flicker as the frame-to-frame brightness jitter.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from navig_video.lab.common import VideoLabError, frames, out_name, probe

MEASURE_W = 320
MIN_POINTS = 12


@dataclass
class Steadiness:
    shake_px: float
    flicker: float
    unreliable_pct: float = 0.0  # frame pairs whose motion could not be measured confidently


@dataclass
class StabilizeResult:
    source: str
    output: str
    before: Steadiness
    after: Steadiness
    deflicker: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def measure(path: Path | str, *, max_frames: int = 600) -> Steadiness:
    """Camera shake from tracked corners (Lucas–Kanade, median shift per frame pair) and flicker."""
    import cv2

    info = probe(path)
    h = int(round(MEASURE_W * info.height / info.width / 2) * 2)
    prev, dx, dy, luma, weak = None, [], [], [], 0
    for i, f in enumerate(frames(path, width=MEASURE_W, height=h, gray=True)):
        if i >= max_frames:
            break
        luma.append(float(f.mean()))
        if prev is not None:
            pts = cv2.goodFeaturesToTrack(prev, maxCorners=200, qualityLevel=0.01, minDistance=8)
            ok = False
            if pts is not None and len(pts) >= MIN_POINTS:
                nxt, st, _err = cv2.calcOpticalFlowPyrLK(prev, f, pts, None, winSize=(21, 21), maxLevel=3)
                good = st.reshape(-1) == 1
                if good.sum() >= MIN_POINTS:
                    d = (nxt[good] - pts[good]).reshape(-1, 2)
                    dx.append(float(np.median(d[:, 0])))
                    dy.append(float(np.median(d[:, 1])))
                    ok = True
            if not ok:  # too little texture to measure this pair: count it, don't invent motion
                dx.append(0.0)
                dy.append(0.0)
                weak += 1
        prev = f
    if len(dx) < 5:
        raise VideoLabError("too few frames to measure")
    scale = info.width / MEASURE_W

    def jitter(v: list[float]) -> float:
        p = np.cumsum(v)
        k = 15
        smooth = np.convolve(np.pad(p, (k, k), mode="edge"), np.ones(2 * k + 1) / (2 * k + 1), "valid")
        return float(np.std(p - smooth))

    shake = float(np.hypot(jitter(dx), jitter(dy)) * scale)
    lv = np.array(luma)
    trend = np.convolve(np.pad(lv, (5, 5), mode="edge"), np.ones(11) / 11, "valid")
    flicker = float(np.std(lv - trend))
    return Steadiness(round(shake, 2), round(flicker, 3), round(100 * weak / max(1, len(dx)), 1))


def stabilize(src: Path | str, *, smoothing: int = 30, deflicker: bool = False, out_dir: Path | str | None = None) -> StabilizeResult:
    path = Path(src).resolve()
    info = probe(path)
    exe = shutil.which("ffmpeg")
    if not exe:
        raise VideoLabError("ffmpeg is not on PATH")
    before = measure(path)
    dst = out_name(path, out_dir, "stable", ".mp4").resolve()
    with tempfile.TemporaryDirectory(prefix="navig-stab-") as td:
        # vid.stab takes its transforms file inside the filter string; a bare name in the
        # working directory avoids every Windows path-escaping trap.
        common = [exe, "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", str(path)]
        p1 = subprocess.run([*common, "-vf", "vidstabdetect=shakiness=6:accuracy=12:result=t.trf", "-f", "null", "-"],  # noqa: S603
                            cwd=td, capture_output=True, timeout=3600, check=False)
        if p1.returncode != 0 or not (Path(td) / "t.trf").exists():
            raise VideoLabError("analysing the motion failed (does this ffmpeg have vid.stab?)")
        vf = f"vidstabtransform=input=t.trf:smoothing={int(smoothing)}:optzoom=1:interpol=bicubic,unsharp=5:5:0.6"
        if deflicker:
            vf += ",deflicker=mode=pm:size=10"
        p2 = subprocess.run([*common, "-vf", vf, "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",  # noqa: S603
                             *(["-c:a", "copy"] if info.has_audio else []), str(dst)],
                            cwd=td, capture_output=True, timeout=3600, check=False)
        if p2.returncode != 0:
            tail = p2.stderr.decode("utf-8", "replace").strip().splitlines()
            raise VideoLabError(f"stabilising failed: {tail[-1] if tail else 'no output'}")
    after = measure(dst)
    res = StabilizeResult(str(path), str(dst), before, after, deflicker)
    (dst.parent / (dst.name + ".json")).write_text(json.dumps(res.to_dict(), indent=2), encoding="utf-8")
    return res
