"""Highlight recap: the liveliest moments of a long video, cut to a short recap.

Every 4-second window is scored on its sound (louder and more varied than the video's own
norm), its picture (frame-difference motion) and whether a shot change falls inside it. The
best windows that don't overlap are taken until the recap is long enough, put back in their
original order and joined, with short fades so the sound never clicks.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from navig_video.lab.common import VideoLabError, audio_energy, ffmpeg, motion_profile, out_name, probe


@dataclass
class Moment:
    start: float
    end: float
    score: float


@dataclass
class RecapResult:
    source: str
    moments: list[Moment]
    output: str | None = None
    seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm(v: np.ndarray) -> np.ndarray:
    if v.size == 0 or np.ptp(v) < 1e-9:
        return np.zeros_like(v)
    return (v - v.min()) / np.ptp(v)


def score_windows(duration: float, at: np.ndarray, energy: np.ndarray, mt: np.ndarray, motion: np.ndarray,
                  cuts: list[float], *, window: float = 4.0, step: float = 1.0) -> list[Moment]:
    starts = np.arange(0.0, max(0.0, duration - window) + 1e-6, step)
    e = [float(np.mean(energy[(at >= s) & (at < s + window)])) if ((at >= s) & (at < s + window)).any() else -90.0 for s in starts]
    var = [float(np.std(energy[(at >= s) & (at < s + window)])) if ((at >= s) & (at < s + window)).any() else 0.0 for s in starts]
    m = [float(np.mean(motion[(mt >= s) & (mt < s + window)])) if ((mt >= s) & (mt < s + window)).any() else 0.0 for s in starts]
    c = [float(any(s < x < s + window for x in cuts)) for s in starts]
    total = 0.4 * _norm(np.array(e)) + 0.15 * _norm(np.array(var)) + 0.3 * _norm(np.array(m)) + 0.15 * np.array(c)
    return [Moment(round(float(s), 2), round(float(s + window), 2), round(float(t), 3)) for s, t in zip(starts, total)]


def recap(src: Path | str, *, seconds: float = 60.0, window: float = 4.0, out_dir: Path | str | None = None) -> RecapResult:
    from navig_audio.lab.score import detect_cuts

    path = Path(src)
    info = probe(path)
    if info.duration <= seconds:
        raise VideoLabError(f"the video is only {info.duration:.0f} s — a recap must be shorter than the source")
    at, energy = audio_energy(path)
    mt, motion = motion_profile(path)
    try:
        cuts = detect_cuts(path)
    except Exception:  # noqa: BLE001 — no scene detector: score on sound and motion alone
        cuts = []
    cands = sorted(score_windows(info.duration, at, energy, mt, motion, cuts, window=window), key=lambda m: -m.score)
    chosen: list[Moment] = []
    for m in cands:
        if all(m.end <= o.start or m.start >= o.end for o in chosen):
            chosen.append(m)
        if sum(x.end - x.start for x in chosen) >= seconds:
            break
    chosen.sort(key=lambda m: m.start)
    parts = []
    for i, m in enumerate(chosen):
        d = m.end - m.start
        parts.append(f"[0:v]trim=start={m.start}:end={m.end},setpts=PTS-STARTPTS,fade=t=in:d=0.15,"
                     f"fade=t=out:st={d - 0.15:.3f}:d=0.15[v{i}]")
        if info.has_audio:
            parts.append(f"[0:a]atrim=start={m.start}:end={m.end},asetpts=PTS-STARTPTS,afade=t=in:d=0.1,"
                         f"afade=t=out:st={d - 0.1:.3f}:d=0.1[a{i}]")
    n = len(chosen)
    if info.has_audio:
        graph = ";".join(parts) + ";" + "".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[v][a]"
        maps = ["-map", "[v]", "-map", "[a]", "-c:a", "aac", "-b:a", "192k"]
    else:
        graph = ";".join(parts) + ";" + "".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[v]"
        maps = ["-map", "[v]"]
    dst = out_name(path, out_dir, "recap", ".mp4")
    with tempfile.TemporaryDirectory(prefix="navig-recap-") as td:
        script = Path(td) / "g.txt"
        script.write_text(graph, encoding="utf-8")
        ffmpeg("-i", str(path), "-filter_complex_script", str(script), *maps, "-c:v", "libx264", "-preset", "medium",
               "-crf", "20", "-pix_fmt", "yuv420p", str(dst), what="cutting the recap")
    res = RecapResult(str(path), chosen, str(dst), round(sum(m.end - m.start for m in chosen), 2))
    (dst.parent / (dst.name + ".json")).write_text(json.dumps(res.to_dict(), indent=2), encoding="utf-8")
    return res
