"""Chapters and show notes from an episode's own words.

The transcript is made on this machine. Chapter boundaries are only ever placed at the
start of a sentence, so a chapter never opens mid-word. With an AI configured, the AI
reads the timestamped sentences and names the chapters and writes the show notes; its
timestamps are snapped back onto real sentence starts. Without one, chapters are placed
at the longest pauses and titled with their opening words, and the notes say so.

Outputs: ``<stem>.chapters.json``, ``<stem>.show-notes.md`` and a copy of the audio with the
chapters embedded (MP3/M4A keep their codec, ``-c copy``; WAV becomes M4A, which can hold them).
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from navig_audio.lab.common import LabError, Sentence, ask_ai, ffmpeg, json_from_ai, mmss, out_name, sentences, words

SYSTEM = ("You write podcast chapter markers and show notes. You only use what the transcript says. "
          "Reply with JSON only.")
MAX_PROMPT_CHARS = 24000


@dataclass
class Chapter:
    start: float
    title: str


@dataclass
class ChapterResult:
    source: str
    duration_s: float
    chapters: list[Chapter]
    summary: str
    notes: list[str] = field(default_factory=list)
    by: str = "ai"  # ai · pauses
    files: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _min_len(duration: float, min_chapter_s: float) -> float:
    return min(min_chapter_s, max(10.0, duration / 4))


def by_pauses(sents: list[Sentence], duration: float, *, min_chapter_s: float = 120.0) -> list[Chapter]:
    """Local fallback: the longest pauses that leave every chapter at least ``min_chapter_s`` long."""
    if not sents:
        return [Chapter(0.0, "Episode")]
    floor = _min_len(duration, min_chapter_s)
    gaps = sorted(((b.start - a.end, i + 1) for i, (a, b) in enumerate(zip(sents, sents[1:]))), reverse=True)
    starts = [0.0]
    for _gap, idx in gaps:
        t = sents[idx].start
        if all(abs(t - s) >= floor for s in starts) and duration - t >= floor:
            starts.append(t)
    starts.sort()
    out = []
    for t in starts:
        first = next((s for s in sents if s.start >= t - 1e-6), sents[0])
        title = " ".join(first.text.split()[:6]).rstrip(",.;:") or "Chapter"
        out.append(Chapter(round(t, 2), title))
    return out


def _snap(t: float, sents: list[Sentence]) -> float:
    return min((s.start for s in sents), key=lambda s: abs(s - t)) if sents else 0.0


def by_ai(sents: list[Sentence], duration: float, *, min_chapter_s: float = 120.0, ask=ask_ai) -> tuple[list[Chapter], str, list[str]]:
    lines, used = [], 0
    for s in sents:
        line = f"[{mmss(s.start)}|{s.start:.1f}] {s.text}"
        if used + len(line) > MAX_PROMPT_CHARS:
            lines.append("[… transcript truncated]")
            break
        lines.append(line)
        used += len(line) + 1
    want = max(1, min(12, int(duration // _min_len(duration, min_chapter_s))))
    prompt = (f"Episode length: {mmss(duration)}. Each line is [mm:ss|seconds] sentence.\n\n" + "\n".join(lines) +
              f"\n\nReturn JSON: {{\"chapters\": [{{\"start\": <seconds from a line>, \"title\": \"<= 7 words\"}}], "
              f"\"summary\": \"2-3 sentences\", \"notes\": [\"3-6 key points\"]}}. About {want} chapters; "
              "the first starts at 0. Titles in the transcript's language.")
    data = json_from_ai(ask(prompt, system=SYSTEM))
    raw = data.get("chapters") if isinstance(data, dict) else None
    if not isinstance(raw, list) or not raw:
        raise LabError("the AI returned no chapters")
    floor = _min_len(duration, min_chapter_s) / 2
    chapters: list[Chapter] = []
    for c in sorted(raw, key=lambda c: float(c.get("start", 0) or 0)):
        try:
            t = _snap(float(c.get("start", 0)), sents)
        except (TypeError, ValueError):
            continue
        title = str(c.get("title", "")).strip()[:80] or "Chapter"
        if chapters and t - chapters[-1].start < floor:
            continue
        chapters.append(Chapter(round(t, 2), title))
    if not chapters or chapters[0].start > 0.5:
        chapters.insert(0, Chapter(0.0, chapters[0].title if chapters else "Introduction"))
    chapters[0].start = 0.0
    notes = [str(n).strip() for n in (data.get("notes") or []) if str(n).strip()][:8]
    return chapters, str(data.get("summary", "")).strip(), notes


def embed(src: Path, chapters: list[Chapter], duration: float, dst: Path) -> Path:
    """A copy of the audio with chapter markers (ffmetadata, stream copy where the container allows)."""
    meta = [";FFMETADATA1"]
    ends = [c.start for c in chapters[1:]] + [duration]
    for c, end in zip(chapters, ends):
        title = c.title.replace("=", "\\=").replace(";", "\\;").replace("#", "\\#").replace("\n", " ")
        meta += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(c.start * 1000)}", f"END={int(end * 1000)}", f"title={title}"]
    with tempfile.TemporaryDirectory(prefix="navig-chapters-") as td:
        mf = Path(td) / "meta.txt"
        mf.write_text("\n".join(meta) + "\n", encoding="utf-8")
        codec = ["-c", "copy"] if src.suffix.lower() in (".mp3", ".m4a", ".m4b", ".aac") else ["-c:a", "aac", "-b:a", "192k"]
        ffmpeg("-i", str(src), "-i", str(mf), "-map", "0:a", "-map_metadata", "1", "-map_chapters", "1",
               *codec, str(dst), what="embedding the chapters")
    return dst


def notes_markdown(r: ChapterResult) -> str:
    out = [f"# {Path(r.source).stem}", ""]
    if r.summary:
        out += [r.summary, ""]
    out += ["## Chapters", ""] + [f"- **{mmss(c.start)}** {c.title}" for c in r.chapters]
    if r.notes:
        out += ["", "## In this episode", ""] + [f"- {n}" for n in r.notes]
    if r.by == "pauses":
        out += ["", "_Chapters placed at the longest pauses; titles are each chapter's opening words "
                "(no AI was available to name them)._"]
    return "\n".join(out) + "\n"


def chapters(src: Path | str, *, out_dir: Path | str | None = None, min_chapter_s: float = 120.0, use_ai: bool = True,
             model: str = "small", language: str | None = None, word_list: list[dict] | None = None,
             ask=ask_ai) -> ChapterResult:
    path = Path(src)
    if word_list is None:
        word_list, _lang, duration = words(path, model=model, language=language)
    else:
        from navig_audio.enhance.analysis import probe

        duration = float(probe(path)["duration_s"])
    sents = sentences(word_list)
    if not sents:
        raise LabError("no speech was recognised — nothing to chapter")
    summary, notes, by = "", [], "pauses"
    chs = None
    if use_ai:
        try:
            chs, summary, notes = by_ai(sents, duration, min_chapter_s=min_chapter_s, ask=ask)
            by = "ai"
        except LabError:
            chs = None
    if chs is None:
        chs = by_pauses(sents, duration, min_chapter_s=min_chapter_s)
    result = ChapterResult(str(path), round(duration, 2), chs, summary, notes, by)
    js = out_name(path, out_dir, "chapters", ".json")
    md = out_name(path, out_dir, "show-notes", ".md")
    ext = path.suffix.lower() if path.suffix.lower() in (".mp3", ".m4a", ".m4b") else ".m4a"
    audio = out_name(path, out_dir, "chaptered", ext)
    audio.unlink(missing_ok=True)  # the reserved placeholder; ffmpeg writes the real file
    embed(path, chs, duration, audio)
    result.files = {"chapters": str(js), "notes": str(md), "audio": str(audio)}
    md.write_text(notes_markdown(result), encoding="utf-8")
    js.write_text(json.dumps(result.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    return result
