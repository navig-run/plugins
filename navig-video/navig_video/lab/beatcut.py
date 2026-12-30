"""Cut to the beat: a montage whose cuts land on the music's beats.

The music's beat grid comes from the shared tracker; every ``beats_per_shot`` beats a new
shot starts, moved onto the nearest real onset (within 60 ms) so the cut lands on the hit. Shots cycle through the clips in order, and from each clip the most active
stretch of the right length is taken (frame-difference motion), moving forward through the
clip each time it comes round. Every shot is scaled to cover one frame size and joined; the
music is the sound, faded out at the end.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from navig_video.lab.common import VideoLabError, ffmpeg, motion_profile, out_name, probe

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
SNAP_S = 0.06


@dataclass
class Shot:
    clip: str
    start: float
    length: float
    at: float  # where it lands in the montage


@dataclass
class BeatCutResult:
    music: str
    bpm: float
    shots: list[Shot]
    output: str | None = None
    size: str = ""
    music_start: float = 0.0  # where in the music the montage starts (the first used beat)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _best_start(times: np.ndarray, motion: np.ndarray, length: float, duration: float, after: float) -> float:
    if duration <= length + 0.05:
        return 0.0
    starts = np.arange(0.0, duration - length, 0.25)
    if motion.size < 2:
        return float(min(after, duration - length))
    scores = np.array([motion[(times >= s) & (times < s + length)].mean() if ((times >= s) & (times < s + length)).any()
                       else 0.0 for s in starts])
    scores = scores + 0.5 * (starts >= after) * scores.max()  # prefer moving forward through the clip
    return float(starts[int(np.argmax(scores))])


def snap(t: float, onsets: list[float], within: float = SNAP_S) -> float:
    """The beat moved onto the nearest real onset (a tracked beat can sit ~30 ms off the hit)."""
    near = min(onsets, key=lambda o: abs(o - t)) if onsets else t
    return round(near if abs(near - t) <= within else t, 4)


def beat_cut(clips: list[Path | str] | Path | str, music: Path | str, *, beats_per_shot: int = 4, seconds: float | None = None,
             size: tuple[int, int] = (1920, 1080), out_dir: Path | str | None = None) -> BeatCutResult:
    from navig_generate.media.beats import BeatError, detect

    if isinstance(clips, (str, Path)) and Path(clips).is_dir():
        files = sorted(p for p in Path(clips).iterdir() if p.suffix.lower() in VIDEO_EXTS)
    else:
        files = [Path(c) for c in (clips if isinstance(clips, list) else [clips])]
    if not files:
        raise VideoLabError("no video clips to cut from")
    try:
        grid = detect(Path(music))
    except BeatError as exc:
        raise VideoLabError(str(exc)) from exc
    beats = list(grid.beats)
    if len(beats) < beats_per_shot + 1:
        raise VideoLabError("the music has too few beats for a montage")
    end_t = min(grid.duration_s or beats[-1], seconds + beats[0] if seconds else 1e9)
    cut_at = [snap(b, list(grid.onsets)) for b in beats[::beats_per_shot] if b < end_t]
    if len(cut_at) < 2:
        raise VideoLabError("not enough beats in that length")
    infos = {f: probe(f) for f in files}
    prof = {f: motion_profile(f) for f in files}
    pos = {f: 0.0 for f in files}
    shots: list[Shot] = []
    for k, (a, b) in enumerate(zip(cut_at, cut_at[1:])):
        f = files[k % len(files)]
        length = b - a
        s = _best_start(*prof[f], length, infos[f].duration, pos[f])
        pos[f] = s + length
        shots.append(Shot(str(f), round(s, 3), round(length, 3), round(a - cut_at[0], 3)))
    total = sum(s.length for s in shots)
    w, h = size
    inputs, parts = [], []
    for i, s in enumerate(shots):
        inputs += ["-ss", f"{s.start:.3f}", "-t", f"{s.length + 0.1:.3f}", "-i", s.clip]
        parts.append(f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1,fps=30,"
                     f"trim=duration={s.length:.4f},setpts=PTS-STARTPTS[v{i}]")
    n = len(shots)
    graph = ";".join(parts) + ";" + "".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[v];" + \
        f"[{n}:a]atrim=start={cut_at[0]:.4f}:duration={total:.4f},asetpts=PTS-STARTPTS," \
        f"afade=t=out:st={max(0.0, total - 1.0):.3f}:d=1[a]"
    dst = out_name(Path(music), out_dir, "beatcut", ".mp4")
    with tempfile.TemporaryDirectory(prefix="navig-beatcut-") as td:
        script = Path(td) / "g.txt"
        script.write_text(graph, encoding="utf-8")
        ffmpeg(*inputs, "-i", str(music), "-filter_complex_script", str(script), "-map", "[v]", "-map", "[a]",
               "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
               str(dst), what="rendering the montage")
    res = BeatCutResult(str(music), round(grid.bpm, 2), shots, str(dst), f"{w}x{h}", music_start=round(cut_at[0], 3))
    (dst.parent / (dst.name + ".json")).write_text(json.dumps(res.to_dict(), indent=2), encoding="utf-8")
    return res
