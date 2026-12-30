"""Captions and translated subtitles, word-timed, in three styles — written and/or burned in.

The transcript is local (faster-whisper word timestamps). Words are grouped into cues that
end at sentence breaks or after ~42 characters / 3.5 s, then written as SRT, WebVTT and ASS.
Styles: ``plain`` (white with an outline), ``box`` (text on a dark box), ``kinetic`` (words
light up as they are spoken). ``translate`` asks your configured AI to translate the cues as a
batch (same count back, or it is refused) — a translated track keeps the original timings.
"""

from __future__ import annotations

import json
import re
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from navig_video.lab.common import VideoLabError, ffmpeg, out_name, probe

STYLES = ("plain", "box", "kinetic")
MAX_CHARS = 42
MAX_CUE_S = 3.5


@dataclass
class Cue:
    start: float
    end: float
    text: str


@dataclass
class CaptionResult:
    source: str
    language: str
    cues: int
    files: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


#: What Whisper says over music, applause or silence: the credit line of the fan-subbed
#: videos it learned from. Burned in, it is a stranger's name on the picture (measured on a
#: music-only take: "... Sous -titres réalisés par l'Amara .org", then translated into two
#: more languages). Matched after the transcriber's spacing is normalised ("Sous -titres",
#: "Amara .org"), and every drop is REPORTED — a filter that silently ate real speech would
#: be worse than the line it removes.
HALLUCINATIONS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"amara\.org",
    r"^sous-titr\w*\s+(r[ée]alis\w*|fait\w*|par)\b",
    r"^(subtitles?|captions?)\s+(by|created|made)\b",
    r"^thanks?\s+for\s+watching\b",
    r"^(редактор|корректор)\s+субтитров\b",
    r"^субтитры\s+(сделал|делал|создавал|подготовил)\w*",
    r"^продолжение\s+следует\b",
))


def _normalised(text: str) -> str:
    t = re.sub(r"\s+([-.'’])", r"\1", text)          # "Sous -titres" / "Amara .org"
    return re.sub(r"^[^\w]+", "", t).strip()            # a leading "..." or dash


def is_hallucination(text: str) -> bool:
    t = _normalised(text)
    return any(rx.search(t) for rx in HALLUCINATIONS)


def drop_hallucinations(cues: list[Cue]) -> tuple[list[Cue], list[str]]:
    """``(kept, dropped texts)`` — the caller reports what was dropped."""
    kept, dropped = [], []
    for c in cues:
        # a cue with no letters at all ("...") is a pause the transcriber punctuated, not speech
        noise = is_hallucination(c.text) or not re.search(r"\w", c.text)
        (dropped.append(c.text) if noise else kept.append(c))
    return kept, dropped


def join_elisions(ws: list[dict]) -> list[dict]:
    """Glue French elisions back together: the transcriber returns ``C`` + ``'est``.

    Left alone, a caption reads "C 'est l 'histoire" — every French take, every line. A token
    that opens with an apostrophe joins the word before it (that word's start, its own end).
    """
    out: list[dict] = []
    for w in ws:
        text = str(w.get("word", ""))
        if out and text.strip()[:1] in ("'", "’"):
            prev = out[-1]
            out[-1] = {**prev, "word": prev["word"].rstrip() + text.strip(), "end": w["end"]}
        else:
            out.append(dict(w))
    return out


def make_cues(ws: list[dict], *, max_chars: int = MAX_CHARS, max_s: float = MAX_CUE_S) -> list[Cue]:
    out: list[Cue] = []
    cur: list[dict] = []

    def flush() -> None:
        if cur:
            out.append(Cue(round(cur[0]["start"], 3), round(cur[-1]["end"], 3), " ".join(w["word"].strip() for w in cur).strip()))
            cur.clear()

    for w in ws:
        if cur and (len(" ".join(x["word"] for x in cur)) + len(w["word"]) > max_chars or w["end"] - cur[0]["start"] > max_s
                    or w["start"] - cur[-1]["end"] > 0.8):
            flush()
        cur.append(w)
        if w["word"].rstrip().endswith((".", "?", "!", "…")):
            flush()
    flush()
    return [c for c in out if c.text]


def _ts(t: float, sep: str) -> str:
    ms = int(round(max(0.0, t) * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def to_srt(cues: list[Cue]) -> str:
    return "\n".join(f"{i}\n{_ts(c.start, ',')} --> {_ts(c.end, ',')}\n{c.text}\n" for i, c in enumerate(cues, 1))


def to_vtt(cues: list[Cue]) -> str:
    return "WEBVTT\n\n" + "\n".join(f"{_ts(c.start, '.')} --> {_ts(c.end, '.')}\n{c.text}\n" for c in cues)


def _ass_time(t: float) -> str:
    cs = int(round(max(0.0, t) * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def to_ass(cues: list[Cue], style: str, width: int, height: int, *, margin_frac: float = 0.08) -> str:
    size = max(18, int(height * 0.045))
    margin = int(height * margin_frac)
    border = 3 if style == "box" else 1
    back = "&H99000000" if style == "box" else "&H00000000"
    head = ("[Script Info]\nScriptType: v4.00+\nWrapStyle: 2\n"
            f"PlayResX: {width}\nPlayResY: {height}\n\n[V4+ Styles]\n"
            "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,"
            "BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
            f"Style: Cap,Arial,{size},&H00FFFFFF,&H00FFFFFF,&H00000000,{back},-1,0,{border},"
            f"{max(2, size // 12)},0,2,{int(width * 0.06)},{int(width * 0.06)},{margin},1\n\n"
            "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n")
    lines = [f"Dialogue: 0,{_ass_time(c.start)},{_ass_time(c.end)},Cap,,0,0,0,,{c.text.replace(chr(10), ' ')}" for c in cues]
    return head + "\n".join(lines) + "\n"


def translate_cues(cues: list[Cue], language: str, *, ask=None) -> list[Cue]:
    from navig_audio.lab.common import LabError, ask_ai, json_from_ai

    ask = ask or ask_ai
    texts = [c.text for c in cues]
    out: list[str] = []
    for i in range(0, len(texts), 60):
        batch = texts[i:i + 60]
        prompt = (f"Translate each subtitle in this JSON array into the language with code {language!r}. Keep each one "
                  f"short enough to read on screen. Return ONLY a JSON array of exactly {len(batch)} strings, same order.\n\n"
                  + json.dumps(batch, ensure_ascii=False))
        try:
            got = json_from_ai(ask(prompt, system="You translate subtitles. Reply with JSON only."))
        except LabError as exc:
            raise VideoLabError(str(exc)) from exc
        if not isinstance(got, list) or len(got) != len(batch):
            raise VideoLabError("the AI returned a different number of subtitles — nothing was written")
        out += [str(x).strip() for x in got]
    return [Cue(c.start, c.end, t) for c, t in zip(cues, out)]


def captions(src: Path | str, *, style: str = "plain", translate: str | None = None, burn: bool = True,
             out_dir: Path | str | None = None, model: str = "small", language: str | None = None,
             word_list: list[dict] | None = None, ask=None) -> CaptionResult:
    from navig_audio.lab.common import LabError, words

    if style not in STYLES:
        raise VideoLabError(f"style is one of {', '.join(STYLES)}")
    path = Path(src)
    info = probe(path)
    if word_list is None:
        if not info.has_audio:
            raise VideoLabError("the video has no sound to caption")
        with tempfile.TemporaryDirectory(prefix="navig-cap-") as td:
            wav = Path(td) / "s.wav"
            ffmpeg("-i", str(path), "-vn", "-ac", "1", "-ar", "16000", str(wav), what="extracting the sound")
            try:
                word_list, lang, _ = words(wav, model=model, language=language)
                word_list = join_elisions(word_list)
            except LabError as exc:
                raise VideoLabError(str(exc)) from exc
    else:
        lang = language or "en"
    cues, dropped = drop_hallucinations(make_cues(word_list))
    if not cues:
        raise VideoLabError("no speech was recognised — nothing to caption"
                            + (f" (dropped a transcriber hallucination: {dropped[0]!r})" if dropped else ""))
    res = CaptionResult(str(path), lang, len(cues))
    tracks = {lang: cues}
    if translate:
        tracks[translate] = translate_cues(cues, translate, ask=ask)
    for code, cs in tracks.items():
        srt = out_name(path, out_dir, code, ".srt")
        srt.write_text(to_srt(cs), encoding="utf-8")
        vtt = srt.with_suffix(".vtt")
        vtt.write_text(to_vtt(cs), encoding="utf-8")
        res.files[f"{code}.srt"], res.files[f"{code}.vtt"] = str(srt), str(vtt)
    if burn:
        from navig_media_core.media.video_edit import escape_filter_path

        code = translate or lang
        with tempfile.TemporaryDirectory(prefix="navig-cap-") as td:
            ass = Path(td) / "c.ass"
            if style == "kinetic":
                from navig_media_core.media.fx import Word, kinetic_ass

                if translate:
                    raise VideoLabError("kinetic captions follow the spoken words — use plain or box for a translation")
                ass.write_text(kinetic_ass([Word(w["word"].strip(), w["start"], w["end"]) for w in word_list if w["word"].strip()]),
                               encoding="utf-8")
            else:
                ass.write_text(to_ass(tracks[code], style, info.width, info.height), encoding="utf-8")
            dst = out_name(path, out_dir, f"captioned-{code}", ".mp4")
            ffmpeg("-i", str(path), "-vf", f"ass='{escape_filter_path(ass)}'", "-c:v", "libx264", "-preset", "medium",
                   "-crf", "19", "-pix_fmt", "yuv420p", "-c:a", "copy", str(dst), what="burning the captions")
        res.files["video"] = str(dst)
    return res
