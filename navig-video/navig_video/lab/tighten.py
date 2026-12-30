"""Talking-head silence cut: the podcast cut list (fillers, long pauses, repeats) applied to
picture and sound together.

The sound is transcribed locally (navig-audio's podcast-edit), the cut list becomes the
spans to keep, and every span is trimmed from picture and sound at the same timestamps and
joined (``concat``), with 10 ms audio fades at each join so no click marks the cut. Sync
cannot drift: both streams are cut from the same numbers.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from navig_video.lab.common import VideoLabError, ffmpeg, out_name, probe

MAX_SPANS = 400
MIN_SPAN_S = 0.12


@dataclass
class TightenResult:
    source: str
    output: str | None
    cuts: list[dict[str, Any]]
    kept_spans: list[tuple[float, float]] = field(default_factory=list)
    removed_s: float = 0.0
    duration_before: float = 0.0
    duration_after: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def keep_spans(cuts: list[tuple[float, float]], duration: float) -> list[tuple[float, float]]:
    spans, pos = [], 0.0
    for a, b in sorted(cuts):
        if a > pos + MIN_SPAN_S:
            spans.append((round(pos, 3), round(a, 3)))
        pos = max(pos, b)
    if duration - pos > MIN_SPAN_S:
        spans.append((round(pos, 3), round(duration, 3)))
    return spans


def tighten(src: Path | str, *, max_pause: float = 0.8, keep_pause: float = 0.25, fillers: bool = True,
            repeats: bool = True, out_dir: Path | str | None = None, model: str = "small", dry_run: bool = False,
            word_list: list[dict] | None = None) -> TightenResult:
    from navig_audio.lab.common import LabError, words
    from navig_audio.lab.podcast_edit import propose_cuts

    path = Path(src)
    info = probe(path)
    if not info.has_audio:
        raise VideoLabError("the video has no sound to find pauses in")
    with tempfile.TemporaryDirectory(prefix="navig-tighten-") as td:
        wav = Path(td) / "sound.wav"
        ffmpeg("-i", str(path), "-vn", "-ac", "1", "-ar", "16000", str(wav), what="extracting the sound")
        try:
            ws, lang, _dur = (word_list, "en", info.duration) if word_list is not None else words(wav, model=model)
        except LabError as exc:
            raise VideoLabError(str(exc)) from exc
    cuts = propose_cuts(ws, lang, info.duration, max_pause=max_pause, keep_pause=keep_pause, cut_fillers=fillers,
                        cut_repeats=repeats)
    spans = keep_spans([(c.start, c.end) for c in cuts], info.duration)
    if len(spans) > MAX_SPANS:
        raise VideoLabError(f"{len(spans)} pieces is more than one pass joins ({MAX_SPANS}) — tighten a shorter part")
    res = TightenResult(str(path), None, [asdict(c) for c in cuts], spans, round(info.duration - sum(b - a for a, b in spans), 2),
                        round(info.duration, 2), round(sum(b - a for a, b in spans), 2))
    if dry_run or not cuts:
        return res
    parts = []
    for i, (a, b) in enumerate(spans):
        fade_out = max(0.0, b - a - 0.01)
        parts.append(f"[0:v]trim=start={a}:end={b},setpts=PTS-STARTPTS[v{i}];"
                     f"[0:a]atrim=start={a}:end={b},asetpts=PTS-STARTPTS,afade=t=in:d=0.01,"
                     f"afade=t=out:st={fade_out:.3f}:d=0.01[a{i}]")
    graph = ";".join(parts) + ";" + "".join(f"[v{i}][a{i}]" for i in range(len(spans))) + \
        f"concat=n={len(spans)}:v=1:a=1[v][a]"
    dst = out_name(path, out_dir, "tight", ".mp4")
    with tempfile.TemporaryDirectory(prefix="navig-tighten-") as td:
        script = Path(td) / "graph.txt"
        script.write_text(graph, encoding="utf-8")
        ffmpeg("-i", str(path), "-filter_complex_script", str(script), "-map", "[v]", "-map", "[a]",
               "-c:v", "libx264", "-preset", "medium", "-crf", "19", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
               str(dst), what="cutting the video")
    res.output = str(dst)
    res.duration_after = round(probe(dst).duration, 2)
    (dst.parent / (dst.name + ".json")).write_text(json.dumps(res.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    return res
