"""One take → every network × language.

A person records ONE video. This turns it into a reviewed package: the take's own words
transcribed with word timings (:mod:`navig_video.lab.captions` — local faster-whisper),
translated cue by cue, the voice put through a named chain, the picture through a named
look, captions burned per language, and then :func:`navig_video.lab.export.variant` cuts
each language master into a distinct, platform-passing file per destination. Nothing is
posted — the package ends at a ``.post.md`` sheet per language for a human to read.

**Every model answer is a file a human can correct.** The transcript lands in
``<stem>.<src>.words.json`` and each translation in ``<stem>.<lang>.cues.json``. A re-run
reuses them as they are, so fixing a mistranslated line is an edit and a re-run — never a
re-bill, and never overwritten by the model again.

**The brand check fails closed.** With a brand-law JSON (``{"sealed": {"names": [...]},
"staff": {...}}`` or a flat list) a language whose captions name one of those words is not
rendered at all; the report says which word, in which cue.

**Captions sit above the networks' own furniture.** The bottom ~22 % of a vertical frame
belongs to the app (caption, music, buttons) on TikTok, Reels and Stories, so cues are
lifted to clear it — the same margin on every destination, because one master feeds them all.

The voice chains are the channel's own recipes (CAST.md): ``architect`` is the narrator's
deepen pass — pitch down with ``asetrate``+``atempo`` so the pace, and therefore the word
timings, stay true — and ``ghost``/``haunt``/``radio`` are the Digital Ghost's frequency
signatures. Loudness is not set here: each destination is mastered to its own target by the
variant step.
"""
from __future__ import annotations

import json
import re
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from navig_video.lab.captions import Cue, drop_hallucinations, join_elisions, make_cues, to_ass, translate_cues
from navig_video.lab.common import VideoLabError, ffmpeg, probe
from navig_video.lab.export import DEFAULT_VARIANTS, PLATFORMS, variant

#: Languages a take can be cut into. The source must be one of them.
LANGS = ("fr", "ru", "en", "es", "de", "it", "pt", "uk")

#: Bottom share of a vertical frame the apps draw over — captions are lifted above it.
SAFE_BOTTOM = 0.24

#: Caption room per network (characters) — what the ``.post.md`` sheet measures against.
CAPTION_LIMITS = {
    "tiktok": 2200, "reels": 2200, "instagram-feed": 2200, "story": 0,
    "shorts (title)": 100, "youtube (title)": 100, "telegram": 1024,
}

VOICES = ("raw", "architect", "ghost", "haunt", "radio")


def _deepen(semis: float, sr: int) -> str:
    ratio = 2 ** (semis / 12)
    return (f"asetrate={sr}*{ratio:.6f},aresample={sr},atempo={1 / ratio:.6f},"
            "equalizer=f=110:t=q:w=0.9:g=3.5,equalizer=f=3200:t=q:w=1.2:g=1.5,"
            "acompressor=threshold=-18dB:ratio=2.5:attack=8:release=160")


def voice_filter(name: str, sample_rate: int = 48000) -> str:
    """The ``-af`` chain for a named voice. ``raw`` is the empty chain."""
    sr = int(sample_rate)
    if name == "raw":
        return ""
    if name == "architect":                       # the narrator's deepen pass, −3 semitones
        return _deepen(-3.0, sr)
    if name == "ghost":                           # the knock: deepen + short reverb
        return _deepen(-3.0, sr) + ",aecho=0.8:0.7:130|210:0.4|0.3"
    if name == "haunt":
        return (f"highpass=f=180,asetrate={sr}*0.94,aresample={sr},atempo=1.0638,"
                "aecho=0.8:0.75:260|640|1200:0.45|0.3|0.2,tremolo=f=1.1:d=0.3")
    if name == "radio":
        return "highpass=f=380,lowpass=f=2900,acrusher=bits=9:mix=0.35:mode=log,tremolo=f=9:d=0.45"
    raise VideoLabError(f"unknown voice {name!r} — one of {', '.join(VOICES)}")


# ── brand ────────────────────────────────────────────────────────────────────


def load_brand_terms(path: Path | str) -> list[str]:
    """Words a caption may never carry: ``sealed`` and ``staff`` (a flat list counts whole)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        return [str(x) for x in data]
    terms: list[str] = []
    for key in ("sealed", "staff"):
        block = data.get(key)
        names = block.get("names") if isinstance(block, dict) else block
        terms += [str(x) for x in (names or []) if not str(x).startswith("$")]
    return terms


def brand_hits(texts: list[str], terms: list[str]) -> list[tuple[str, str]]:
    """``(term, cue)`` for every cue naming a forbidden word (case-insensitive, whole word)."""
    hits = []
    for term in terms:
        rx = re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.IGNORECASE)
        hits += [(term, t) for t in texts if rx.search(t)]
    return hits


# ── captions ─────────────────────────────────────────────────────────────────


def lifted_ass(cues: list[Cue], width: int, height: int, *, style: str = "box") -> str:
    """:func:`captions.to_ass`, lifted above the apps' bottom furniture and made to fit the width.

    The shared style sizes its font from the HEIGHT and never wraps, which on a vertical
    frame pushes a 40-character Russian line off both edges (seen on the first pilot). Here
    the size also answers to the width and libass wraps, so a long cue becomes two lines.
    """
    doc = to_ass(cues, style, width, height, margin_frac=SAFE_BOTTOM)
    size = max(18, int(min(height * 0.045, width * 0.058)))
    doc = doc.replace("WrapStyle: 2", "WrapStyle: 0", 1)
    return re.sub(r"^(Style: Cap,[^,]*,)\d+", rf"\g<1>{size}", doc, count=1, flags=re.M)


def kinetic_doc(word_list: list[dict], height: int) -> str:
    """Word-by-word captions for the spoken language — the words were measured, not guessed."""
    from navig_media_core.media.fx import VERTICAL_H, Word, kinetic_ass

    # kinetic_ass expresses its margin in a 1920-tall frame whatever the real size, and never
    # wraps — three long French words would run off a vertical frame, so let libass wrap
    return kinetic_ass([Word(w["word"].strip(), float(w["start"]), float(w["end"]))
                        for w in word_list if str(w.get("word", "")).strip()],
                       safe_bottom_px=int(VERTICAL_H * SAFE_BOTTOM)).replace("WrapStyle: 2", "WrapStyle: 0", 1)


# ── the take ─────────────────────────────────────────────────────────────────


@dataclass
class LangResult:
    lang: str
    master: str | None = None
    outputs: list[dict[str, Any]] = field(default_factory=list)
    sheet: str | None = None
    blocked: list[str] = field(default_factory=list)
    ok: bool = False


@dataclass
class TakeReport:
    source: str
    out_dir: str
    source_lang: str
    voice: str
    look: str | None
    platforms: list[str]
    langs: list[LangResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    dry_run: bool = False

    @property
    def ok(self) -> bool:
        return self.dry_run or (bool(self.langs) and all(r.ok for r in self.langs))

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["ok"] = self.ok
        return d


Transcribe = Callable[[Path, str], list[dict]]


def _local_words(wav: Path, lang: str) -> list[dict]:
    from navig_audio.lab.common import LabError, words

    try:
        word_list, _, _ = words(wav, language=lang)
    except LabError as exc:
        raise VideoLabError(str(exc)) from exc
    return [{"word": w["word"], "start": round(float(w["start"]), 3), "end": round(float(w["end"]), 3)}
            for w in join_elisions(word_list)]


def _look_filter(look: str | None, width: int, height: int) -> str:
    if not look or look == "none":
        return ""
    try:
        from navig_pipeline.looks import LOOKS, resolve
    except ImportError as exc:  # pragma: no cover - environment
        raise VideoLabError("--look needs navig-pipeline installed") from exc
    found = resolve(look)
    if found is None:
        raise VideoLabError(f"unknown look {look!r} — one of {', '.join(LOOKS)}")
    return found.picture_filter(width=width, height=height)


def _sheet(stem: str, lang: str, cues: list[Cue], outputs: list[dict[str, Any]]) -> str:
    text = " ".join(c.text for c in cues).strip()
    rows = "\n".join(
        f"- **{o['platform']}** — `{Path(o['output']).name if o.get('output') else '—'}`"
        f"{'' if o.get('ok') else ' ✗ ' + ', '.join(o.get('failed', []))}" for o in outputs)
    room = "\n".join(
        f"- {net}: " + ("no caption field" if lim == 0 else
                        f"{len(text)}/{lim}" + (" ⚠ longer than the field" if len(text) > lim else ""))
        for net, lim in CAPTION_LIMITS.items())
    return (f"# {stem} · {lang}\n\nNothing here has been posted. Read it, correct it, then publish by hand "
            f"or through the approval queue.\n\n## Files\n\n{rows}\n\n## The take's words ({lang})\n\n"
            f"{text or '(no speech)'}\n\n## Caption room\n\n{room}\n\n## Corrections\n\n"
            f"Edit `{stem}.{lang}.cues.json` (or the source `words.json`) and run the same "
            f"`navig video take` again — the edit is kept and nothing is re-billed.\n")


def _read_cues(path: Path) -> list[Cue]:
    return [Cue(float(c["start"]), float(c["end"]), str(c["text"]))
            for c in json.loads(path.read_text(encoding="utf-8"))]


def take(src: Path | str, *, langs: list[str], source_lang: str, voice: str = "raw",
         look: str | None = None, platforms: list[str] | None = None, out_dir: Path | str | None = None,
         brand_law: Path | str | None = None, captions: str = "kinetic", dry_run: bool = False,
         transcriber: Transcribe | None = None, ask: Callable[..., str] | None = None) -> TakeReport:
    """Run one take through the line. See the module docstring for the contract.

    ``captions``: ``kinetic`` (the spoken language word by word, translations as boxed lines),
    ``box``, ``plain`` or ``none``. ``transcriber``/``ask`` are seams for tests.
    """
    path = Path(src)
    if not path.is_file():
        raise VideoLabError(f"no such take: {path}")
    langs = list(dict.fromkeys(x.strip().lower() for x in langs if x.strip()))
    source_lang = source_lang.strip().lower()
    bad = [x for x in [*langs, source_lang] if x not in LANGS]
    if bad:
        raise VideoLabError(f"unsupported language(s) {', '.join(bad)} — one of {', '.join(LANGS)}")
    if source_lang not in langs:
        langs.insert(0, source_lang)
    if captions not in ("kinetic", "box", "plain", "none"):
        raise VideoLabError("captions is one of kinetic, box, plain, none")
    wanted = list(dict.fromkeys(platforms or DEFAULT_VARIANTS))
    unknown = [p for p in wanted if p not in PLATFORMS]
    if unknown:
        raise VideoLabError(f"unknown destination(s) {', '.join(unknown)} — one of {', '.join(PLATFORMS)}")
    voice_filter(voice)                                     # refuse a bad name before any work
    terms = load_brand_terms(brand_law) if brand_law else []

    base = Path(out_dir) if out_dir else path.parent / f"{path.stem}-take"
    stem = path.stem
    report = TakeReport(str(path), str(base), source_lang, voice, look, wanted, dry_run=dry_run)
    words_file = base / f"{stem}.{source_lang}.words.json"
    if dry_run:
        if captions != "none":
            report.notes.append(f"transcript: {'reuse ' + words_file.name if words_file.exists() else 'transcribe locally (' + source_lang + ')'}")
        for lang in langs:
            if lang != source_lang and captions != "none":
                cf = base / f"{stem}.{lang}.cues.json"
                report.notes.append(f"{lang}: {'reuse ' + cf.name if cf.exists() else 'translate from ' + source_lang + ' (one AI call)'}")
            report.langs.append(LangResult(lang))
        report.notes.append(f"{len(langs)} master(s) × {len(wanted)} destination(s) = {len(langs) * len(wanted)} file(s)")
        return report

    base.mkdir(parents=True, exist_ok=True)
    info = probe(path)
    word_list: list[dict] = []
    src_cues: list[Cue] = []
    if captions != "none":
        if words_file.exists():
            word_list = json.loads(words_file.read_text(encoding="utf-8"))
        elif info.has_audio:
            with tempfile.TemporaryDirectory(prefix="navig-take-") as td:
                wav = Path(td) / "take.wav"
                ffmpeg("-i", str(path), "-vn", "-ac", "1", "-ar", "16000", str(wav), what="extracting the sound")
                word_list = (transcriber or _local_words)(wav, source_lang)
            words_file.write_text(json.dumps(word_list, ensure_ascii=False, indent=1), encoding="utf-8")
        src_cues, dropped = drop_hallucinations(make_cues(word_list))
        if dropped:
            report.notes += [f"dropped a transcriber hallucination: {d!r}" for d in dropped]
            # the word-by-word captions read the words, not the cues: keep only the words
            # that fall inside a kept cue
            word_list = [w for w in word_list
                         if any(c.start - 0.01 <= float(w["start"]) <= c.end + 0.01 for c in src_cues)]
        if not src_cues:
            report.notes.append("no speech recognised — the take goes out without captions")

    look_vf = _look_filter(look, info.width, info.height)
    # the deepen pass re-labels the sample rate, so it must be the take's own or the pace drifts
    af = voice_filter(voice, info.sample_rate or 48000) if info.has_audio else ""
    masters = base / "_masters"
    for lang in langs:
        res = LangResult(lang)
        report.langs.append(res)
        cues: list[Cue] = []
        if lang == source_lang:
            cues = src_cues
        elif src_cues:
            cf = base / f"{stem}.{lang}.cues.json"
            if cf.exists():
                cues = _read_cues(cf)
            else:
                cues = translate_cues(src_cues, lang, ask=ask)
                cf.write_text(json.dumps([asdict(c) for c in cues], ensure_ascii=False, indent=1), encoding="utf-8")
        hits = brand_hits([c.text for c in cues], terms)
        if hits:
            res.blocked = [f"{term!r} in: {line}" for term, line in hits]
            continue
        vf = [look_vf] if look_vf else []
        if cues:
            ass = base / f"{stem}.{lang}.ass"
            if captions == "kinetic" and lang == source_lang:
                ass.write_text(kinetic_doc(word_list, info.height), encoding="utf-8")
            else:
                ass.write_text(lifted_ass(cues, info.width, info.height,
                                          style="box" if captions == "kinetic" else captions), encoding="utf-8")
            from navig_media_core.media.video_edit import escape_filter_path

            vf.append(f"ass='{escape_filter_path(ass)}'")
        masters.mkdir(exist_ok=True)
        master = masters / f"{stem}.{lang}.mp4"
        args = ["-i", str(path)]
        if vf:
            args += ["-vf", ",".join(vf)]
        if af:
            args += ["-af", af]
        args += ["-c:v", "libx264", "-crf", "17", "-preset", "medium", "-pix_fmt", "yuv420p"]
        args += ["-c:a", "aac", "-b:a", "192k"] if info.has_audio else ["-an"]
        ffmpeg(*args, str(master), what=f"rendering the {lang} master")
        res.master = str(master)
        rep = variant(master, wanted, out_dir=base / lang)
        res.outputs = [{"platform": o.platform, "output": o.output, "ok": o.ok,
                        "failed": [i.id for i in o.items if not i.ok]} for o in rep.outputs]
        report.notes += [f"{lang}: {n}" for n in rep.notes]
        sheet = base / f"{stem}.{lang}.post.md"
        sheet.write_text(_sheet(stem, lang, cues, res.outputs), encoding="utf-8")
        res.sheet = str(sheet)
        res.ok = rep.ok
    (base / "take.json").write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=1), encoding="utf-8")
    return report
