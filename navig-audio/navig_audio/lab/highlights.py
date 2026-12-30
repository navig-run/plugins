"""Highlight clips: the strongest moments of an episode as captioned vertical videos.

Candidates are runs of whole sentences 30–60 s long (they start and end where the speaker
did). Each is scored locally — vocal energy and its movement, speaking pace, a hook in the
opening sentence (a question, an exclamation, a number) and a clean ending pause. The top
``count`` that don't overlap become 1080×1920 clips: the video itself reframed to vertical
when the source has picture, otherwise an audiogram (waveform on a plain background). Words
appear as they are spoken (word-timed captions from the local transcript).
"""

from __future__ import annotations

import json
import re
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from navig_audio.lab.common import LabError, Sentence, ffmpeg, frame_db, load, mmss, sentences, to_mono, words

HOOK_RE = re.compile(r"\?|!|\b\d[\d.,%]*\b|\b(never|always|secret|mistake|why|how)\b", re.I)


@dataclass
class Highlight:
    start: float
    end: float
    score: float
    text: str
    reasons: list[str] = field(default_factory=list)
    output: str | None = None


@dataclass
class HighlightsResult:
    source: str
    clips: list[Highlight]
    folder: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _has_video(path: Path) -> bool:
    import shutil
    import subprocess

    exe = shutil.which("ffprobe")
    if not exe:
        raise LabError("ffprobe is not on PATH")
    out = subprocess.run([exe, "-v", "error", "-select_streams", "v", "-show_entries", "stream=codec_name",  # noqa: S603
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False)
    codecs = out.stdout.split()
    return bool(codecs) and not all(c in ("mjpeg", "png") for c in codecs)  # cover art is not video


def rank(sents: list[Sentence], lv: np.ndarray, *, min_s: float = 30.0, max_s: float = 60.0, frame_s: float = 0.02) -> list[Highlight]:
    if not sents:
        return []
    speech = float(np.percentile(lv, 85))
    cands: list[Highlight] = []
    for i in range(len(sents)):
        for j in range(i, len(sents)):
            dur = sents[j].end - sents[i].start
            if dur > max_s:
                break
            if dur < min_s:
                continue
            a, b = int(sents[i].start / frame_s), int(sents[j].end / frame_s)
            seg = lv[a:b]
            if seg.size == 0:
                continue
            voiced = seg[seg > speech - 25]
            energy = float(np.clip((voiced.mean() - (speech - 25)) / 25, 0, 1)) if voiced.size else 0.0
            motion = float(np.clip(voiced.std() / 8, 0, 1)) if voiced.size else 0.0
            n_words = sum(len(s.words) for s in sents[i:j + 1])
            pace = float(np.clip((n_words / dur - 1.5) / 2.0, 0, 1))
            hook = 1.0 if HOOK_RE.search(sents[i].text) else 0.0
            after = sents[j + 1].start - sents[j].end if j + 1 < len(sents) else 1.0
            clean = 1.0 if after >= 0.5 else 0.0
            score = 0.3 * energy + 0.2 * motion + 0.2 * pace + 0.2 * hook + 0.1 * clean
            reasons = [r for r, v in (("energetic", energy > 0.6), ("lively", motion > 0.6), ("fast-paced", pace > 0.6),
                                      ("opens with a hook", hook), ("ends cleanly", clean)) if v]
            text = " ".join(s.text for s in sents[i:j + 1])
            cands.append(Highlight(round(sents[i].start, 2), round(sents[j].end, 2), round(score, 3), text, reasons))
    cands.sort(key=lambda h: -h.score)
    return cands


def pick(cands: list[Highlight], count: int, gap_s: float = 5.0) -> list[Highlight]:
    chosen: list[Highlight] = []
    for c in cands:
        if all(c.end + gap_s <= o.start or c.start >= o.end + gap_s for o in chosen):
            chosen.append(c)
        if len(chosen) == count:
            break
    return sorted(chosen, key=lambda h: h.start)


def _ass(ws: list[dict], start: float, end: float) -> str:
    from navig_media_core.media.fx import Word, kinetic_ass

    clip = [Word(w["word"].strip(), max(0.0, w["start"] - start), max(0.0, w["end"] - start))
            for w in ws if w["start"] >= start - 0.05 and w["end"] <= end + 0.05 and w["word"].strip()]
    return kinetic_ass(clip, group=3)


def render(src: Path, h: Highlight, ws: list[dict], dst: Path, *, video: bool, title: str) -> Path:
    from navig_media_core.media.video_edit import escape_filter_path, vertical_filter

    dur = h.end - h.start
    with tempfile.TemporaryDirectory(prefix="navig-hl-") as td:
        ass = Path(td) / "c.ass"
        ass.write_text(_ass(ws, h.start, h.end), encoding="utf-8")
        subs = f"ass='{escape_filter_path(ass)}'"
        fade = f"afade=t=in:d=0.15,afade=t=out:st={max(0.0, dur - 0.3):.2f}:d=0.3"
        if video:
            ffmpeg("-ss", f"{h.start:.3f}", "-t", f"{dur:.3f}", "-i", str(src), "-vf", f"{vertical_filter()},{subs}",
                   "-af", fade, "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
                   "-c:a", "aac", "-b:a", "160k", "-r", "30", str(dst), what="rendering the clip")
        else:
            safe = re.sub(r"[\\:'\[\],;]", " ", title)[:40]
            graph = (f"color=c=0x101418:s=1080x1920:d={dur:.3f}:r=30[bg];"
                     "[0:a]showwaves=s=1080x420:mode=cline:colors=0x8ea0ff:rate=30,format=rgba[w];"
                     "[bg][w]overlay=0:700[v1];"
                     f"[v1]drawtext=text='{safe}':fontcolor=white:fontsize=64:x=(w-text_w)/2:y=420[v2];"
                     f"[v2]{subs}[v]")
            ffmpeg("-ss", f"{h.start:.3f}", "-t", f"{dur:.3f}", "-i", str(src), "-filter_complex", graph,
                   "-map", "[v]", "-map", "0:a", "-af", fade, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                   "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-shortest", str(dst), what="rendering the audiogram")
    return dst


def highlights(src: Path | str, *, count: int = 5, min_s: float = 30.0, max_s: float = 60.0, out_dir: Path | str | None = None,
               title: str | None = None, render_clips: bool = True, word_list: list[dict] | None = None,
               model: str = "small") -> HighlightsResult:
    from navig_audio.mastering.master import unique_path

    path = Path(src)
    ws = word_list if word_list is not None else words(path, model=model)[0]
    sents = sentences(ws, gap_s=0.6)
    if not sents:
        raise LabError("no speech was recognised — nothing to clip")
    x, sr = load(path, sr=16000, mono=True)
    lv = frame_db(to_mono(x), sr)
    total = x.shape[1] / sr
    if total < min_s:
        min_s, max_s = max(5.0, total / 3), max(10.0, total * 0.6)
    chosen = pick(rank(sents, lv, min_s=min_s, max_s=max_s), count)
    if not chosen:
        raise LabError(f"no run of sentences {min_s:.0f}–{max_s:.0f} s long")
    res = HighlightsResult(str(path), chosen)
    if not render_clips:
        return res
    folder = unique_path((Path(out_dir) if out_dir else path.parent) / f"{path.stem}.highlights")
    folder.mkdir(parents=True)
    video = _has_video(path)
    for k, h in enumerate(chosen, 1):
        h.output = str(render(path, h, ws, folder / f"clip-{k:02d}.mp4", video=video, title=title or path.stem))
    res.folder = str(folder)
    (folder / "highlights.json").write_text(json.dumps(res.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    return res


def summary_line(h: Highlight) -> str:
    return f"{mmss(h.start)}–{mmss(h.end)} · {h.score:.2f} · {', '.join(h.reasons) or 'steady'}"
