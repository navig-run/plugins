"""Podcast auto-edit: fillers, long pauses and stutters out — from a reviewable cut list.

1. **Transcribe locally** (faster-whisper, word timestamps; nothing leaves the machine).
   Whisper tends to tidy fillers away, so it is prompted with a disfluent example —
   still, a filler it does not write down cannot be cut; the report says so.
2. **Propose cuts**: filler words (per language), pauses longer than ``max_pause``
   (shortened to ``keep_pause``, never removed), and immediate repeats ("the the").
3. **Review**: the cut list is a plain JSON file; set ``"keep": true`` on any cut to
   keep it, then apply that file.
4. **Apply**: kept segments are joined with 15 ms equal-power crossfades (no clicks);
   the original is never written; the report says how much time was saved.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

FILLERS = {
    "en": {"um", "umm", "uh", "uhh", "erm", "er", "ah", "hmm", "mm", "mhm", "uhm"},
    "fr": {"euh", "heu", "bah", "ben", "hum", "hein"},
    "ru": {"э", "ээ", "эм", "мм", "ну-у"},
    "de": {"äh", "ähm", "öh", "hm"},
    "es": {"eh", "em", "este", "mmm"},
}
# Whisper mirrors the style of its prompt: a disfluent one keeps disfluencies in.
DISFLUENT_PROMPT = "Umm, so, uh, I was, like, thinking — hmm — the the idea is, uh, simple."
MODEL = "small"
XFADE_S = 0.015
ACTIONS = {"cut", "duck", "repair", "fill"}
BREATH_DUCK_DB = -12.0
# A click's second difference stands 100-1000x above its neighbourhood; voiced speech peaks ~30x.
CLICK_RATIO = 40.0


class PodcastEditError(RuntimeError):
    """Transcription unavailable, bad cut list, or ffmpeg failure."""


@dataclass
class Cut:
    start: float
    end: float
    kind: str  # filler · pause · repeat · breath · click
    text: str
    keep: bool = False
    # cut: remove the span · duck: turn it down (breaths) · repair: patch a click in place ·
    # fill: replace with room tone, keeping the timing (for picture that must stay in sync)
    action: str = "cut"

    @property
    def seconds(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class CutList:
    source: str
    language: str
    duration_s: float
    cuts: list[Cut] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["removable_s"] = round(sum(c.seconds for c in self.cuts if not c.keep and c.action == "cut"), 2)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> CutList:
        try:
            cuts = [Cut(float(c["start"]), float(c["end"]), str(c["kind"]), str(c.get("text", "")),
                        bool(c.get("keep", False)), str(c.get("action", "cut"))) for c in d.get("cuts", [])]
            if bad := sorted({c.action for c in cuts} - ACTIONS):
                raise ValueError(f"unknown action(s) {', '.join(bad)} — use {', '.join(sorted(ACTIONS))}")
            return cls(str(d["source"]), str(d.get("language", "")), float(d["duration_s"]), cuts, str(d.get("note", "")))
        except (KeyError, TypeError, ValueError) as exc:
            raise PodcastEditError(f"not a valid cut list: {exc}") from exc


def transcribe_words(path: Path, *, model: str = MODEL, language: str | None = None) -> tuple[list[dict], str, float]:
    """[{word, start, end}], detected language, duration — local faster-whisper."""
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise PodcastEditError("local transcription needs faster-whisper (pip install faster-whisper)") from exc
    try:
        import ctranslate2

        device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
    except Exception:  # noqa: BLE001 — no CUDA runtime: CPU is fine
        device = "cpu"
    wm = WhisperModel(model, device=device, compute_type="float16" if device == "cuda" else "int8")
    # Decoded samples, not the path: faster-whisper's own PyAV decoder passes
    # `metadata_errors=`, which PyAV 14+ rejects. The path stays the fallback.
    from navig_audio.voice.stt import decode_pcm16k  # noqa: PLC0415

    samples = decode_pcm16k(path)
    segs, info = wm.transcribe(str(path) if samples is None else samples, word_timestamps=True, language=language, vad_filter=False,
                               initial_prompt=DISFLUENT_PROMPT, condition_on_previous_text=False)
    words = []
    for s in segs:
        for w in s.words or []:
            words.append({"word": w.word.strip(), "start": float(w.start), "end": float(w.end)})
    return words, info.language or (language or ""), float(info.duration or 0.0)


def _norm(w: str) -> str:
    return re.sub(r"[^\w\-]+", "", w.lower())


def propose_cuts(words: list[dict], language: str, duration: float, *, max_pause: float = 1.2,
                 keep_pause: float = 0.5, cut_fillers: bool = True, cut_repeats: bool = True) -> list[Cut]:
    fillers = FILLERS.get(language[:2], set()) | FILLERS["en"]
    cuts: list[Cut] = []
    for i, w in enumerate(words):
        token = _norm(w["word"])
        if cut_fillers and token in fillers:
            # Take the filler and the breath right after it, but not into the next word.
            nxt = words[i + 1]["start"] if i + 1 < len(words) else w["end"]
            cuts.append(Cut(round(w["start"], 3), round(min(nxt, w["end"] + 0.15), 3), "filler", w["word"]))
            continue
        if cut_repeats and i + 1 < len(words) and token and token == _norm(words[i + 1]["word"]) and len(token) > 1:
            cuts.append(Cut(round(w["start"], 3), round(words[i + 1]["start"], 3), "repeat", f"{w['word']} {words[i + 1]['word']}"))
    for a, b in zip(words, words[1:]):
        gap = b["start"] - a["end"]
        if gap > max_pause:
            mid = a["end"] + keep_pause / 2
            cuts.append(Cut(round(mid, 3), round(b["start"] - keep_pause / 2, 3), "pause", f"{gap:.1f}s pause"))
    cuts = [c for c in cuts if c.seconds >= 0.05]
    cuts.sort(key=lambda c: c.start)
    merged: list[Cut] = []
    for c in cuts:  # overlaps merge so nothing is cut twice
        if merged and c.start <= merged[-1].end:
            merged[-1].end = max(merged[-1].end, c.end)
            merged[-1].text += f" + {c.text}"
        else:
            merged.append(c)
    return merged


def detect_breaths(mono: np.ndarray, sr: int, words: list[dict], *, min_s: float = 0.1) -> list[Cut]:
    """Breaths between words: quiet, broadband, airy (centroid 0.8–6 kHz), 0.1–1.2 s long."""
    n = int(sr * 0.02)
    count = len(mono) // n
    if count < 5:
        return []
    fr = mono[: count * n].reshape(count, n) * np.hanning(n)
    spec = np.abs(np.fft.rfft(fr, axis=1)) ** 2 + 1e-12
    freqs = np.fft.rfftfreq(n, 1 / sr)
    lv = 10 * np.log10(spec.sum(1) / n + 1e-12)
    flat = np.exp(np.log(spec).mean(1)) / spec.mean(1)
    cen = (spec * freqs).sum(1) / spec.sum(1)
    speech = np.percentile(lv, 85)
    floor = np.percentile(lv, 3)  # the room between words; speech fills most frames
    airy = (lv > floor + 6) & (lv < speech - 12) & (flat > 0.12) & (cen > 800) & (cen < 6000)
    cuts = []
    for a, b in zip(words, words[1:]):
        g0, g1 = a["end"] + 0.03, b["start"] - 0.03
        if not 0.12 <= g1 - g0 <= 1.2:
            continue
        f0, f1 = int(g0 / 0.02), int(g1 / 0.02)
        run, best = 0, (0, 0)
        for k in range(f0, min(f1, count)):
            run = run + 1 if airy[k] else 0
            if run > best[1] - best[0]:
                best = (k - run + 1, k + 1)
        if (best[1] - best[0]) * 0.02 >= min_s:
            cuts.append(Cut(round(best[0] * 0.02, 3), round(best[1] * 0.02, 3), "breath", "breath", action="duck"))
    return cuts


def detect_clicks(mono: np.ndarray, sr: int, *, max_per_s: float = 2.0) -> list[Cut]:
    """Mouth clicks: sub-3 ms spikes in the second difference, far above their neighbourhood."""
    d2 = np.abs(np.diff(mono.astype(np.float64), 2))
    if d2.size < sr // 10:
        return []
    win = int(sr * 0.05)
    local = np.convolve(d2, np.ones(win) / win, mode="same") + 1e-9
    ratio = d2 / local
    hits = np.nonzero(ratio > CLICK_RATIO)[0]
    limit = max(1, int(max_per_s * len(mono) / sr))
    picked: list[int] = []
    for h in hits[np.argsort(-ratio[hits])]:  # strongest first, so a cap never drops a real click
        if all(abs(h - q) > int(0.01 * sr) for q in picked):
            picked.append(int(h))
        if len(picked) == limit:
            break
    half = int(0.0015 * sr)
    return [Cut(round(max(0, h - half) / sr, 4), round((h + half) / sr, 4), "click", "mouth click", action="repair")
            for h in sorted(picked)]


def analyse(src: Path | str, *, model: str = MODEL, language: str | None = None, breaths: bool = False,
            clicks: bool = False, **kw: Any) -> CutList:
    path = Path(src)
    words, lang, dur = transcribe_words(path, model=model, language=language)
    cuts = propose_cuts(words, lang, dur, **kw)
    if breaths or clicks:
        x, sr, _ch = _decode(path)
        mono = x.mean(0)
        extra = (detect_breaths(mono, sr, words) if breaths else []) + (detect_clicks(mono, sr) if clicks else [])
        taken = [(c.start, c.end) for c in cuts]
        cuts += [c for c in extra if not any(c.start < b and c.end > a for a, b in taken)]
        cuts.sort(key=lambda c: c.start)
    note = ("Fillers are found only where the transcript wrote them down; listen to the result."
            if words else "No speech was recognised — nothing to cut.")
    return CutList(str(path), lang, dur, cuts, note)


def _decode(path: Path) -> tuple[np.ndarray, int, int]:
    from navig_audio.enhance.analysis import decode, probe

    info = probe(path)
    return decode(path, info["sample_rate"], info["channels"]), info["sample_rate"], info["channels"]


def _in_place(x: np.ndarray, sr: int, cuts: list[Cut], room: np.ndarray | None) -> np.ndarray:
    """Apply duck / repair / fill — the actions that keep the length."""
    y = x.copy()
    ramp = int(0.02 * sr)
    for c in cuts:
        a, b = max(0, int(c.start * sr)), min(y.shape[1], int(c.end * sr))
        if b <= a:
            continue
        if c.action == "duck":
            g = np.full(b - a, 10 ** (BREATH_DUCK_DB / 20), np.float32)
            r = min(ramp, (b - a) // 2)
            if r:
                g[:r] = np.linspace(1, g[r], r)
                g[-r:] = np.linspace(g[-r - 1], 1, r)
            y[:, a:b] *= g
        elif c.action == "repair":
            lo, hi = max(2, a - 2), min(y.shape[1] - 3, b + 2)
            if hi <= lo:
                continue
            xs = np.array([lo - 2, lo - 1, hi + 1, hi + 2])
            for chn in range(y.shape[0]):  # cubic bridge across the click from its clean neighbours
                coef = np.polyfit(xs, y[chn, xs], 3)
                y[chn, lo:hi + 1] = np.polyval(coef, np.arange(lo, hi + 1))
        elif c.action == "fill":
            n = b - a
            tone = room[:, :n] if room is not None and room.shape[1] >= n else np.zeros((y.shape[0], n), np.float32)
            xf = min(int(XFADE_S * sr), n // 2)
            seg = tone.copy()
            if xf > 1:
                t = np.linspace(0, np.pi / 2, xf)
                seg[:, :xf] = y[:, a:a + xf] * np.cos(t) ** 2 + tone[:, :xf] * np.sin(t) ** 2
                seg[:, -xf:] = tone[:, -xf:] * np.cos(t) ** 2 + y[:, b - xf:b] * np.sin(t) ** 2
            y[:, a:b] = seg
    return y


def apply_cuts(cutlist: CutList, *, out_dir: Path | str | None = None, keep_timing: bool = False) -> tuple[Path, float]:
    """Apply the reviewed cut list. Returns (file, seconds removed).

    ``keep_timing`` turns every removal into a room-tone fill, so the file keeps its length
    (for audio that must stay in sync with picture).
    """
    from navig_audio.enhance.engine import output_name

    src = Path(cutlist.source)
    if not src.is_file():
        raise PodcastEditError(f"the source is gone: {src}")
    x, sr, ch = _decode(src)
    n = x.shape[1]
    active = sorted((c for c in cutlist.cuts if not c.keep), key=lambda c: c.start)
    if keep_timing:
        active = [Cut(c.start, c.end, c.kind, c.text, c.keep, "fill" if c.action == "cut" else c.action) for c in active]
    room = None
    if any(c.action == "fill" for c in active):
        from navig_audio.lab.common import LabError
        from navig_audio.lab.roomtone import extract

        longest = max((c.seconds for c in active if c.action == "fill"), default=0.0)
        try:
            room = extract(x, sr, seconds=longest + 0.1)
        except LabError:
            room = None  # no room tone in the file: fill with silence
    x = _in_place(x, sr, [c for c in active if c.action != "cut"], room)
    removals = [c for c in active if c.action == "cut"]
    keep_ranges, pos = [], 0
    for c in removals:
        a, b = int(c.start * sr), int(c.end * sr)
        if a > pos:
            keep_ranges.append((pos, min(a, n)))
        pos = max(pos, b)
    if pos < n:
        keep_ranges.append((pos, n))
    xf = int(XFADE_S * sr)
    t = np.linspace(0, np.pi / 2, xf) if xf > 1 else np.zeros(0)
    fin, fout = np.sin(t) ** 2, np.cos(t) ** 2
    out = x[:, keep_ranges[0][0]:keep_ranges[0][1]].copy() if keep_ranges else np.zeros((ch, 0), np.float32)
    for a, b in keep_ranges[1:]:
        seg = x[:, a:b]
        if xf > 1 and out.shape[1] >= xf and seg.shape[1] >= xf:
            out[:, -xf:] = out[:, -xf:] * fout + seg[:, :xf] * fin
            out = np.concatenate([out, seg[:, xf:]], axis=1)
        else:
            out = np.concatenate([out, seg], axis=1)
    dest = Path(out_dir) if out_dir else src.parent
    dest.mkdir(parents=True, exist_ok=True)
    dst = output_name(src, dest, ".wav", "edited")
    exe = shutil.which("ffmpeg")
    if not exe:
        raise PodcastEditError("ffmpeg is not on PATH")
    proc = subprocess.run([exe, "-hide_banner", "-y", "-v", "error", "-f", "f32le", "-ar", str(sr), "-ac", str(ch),  # noqa: S603
                           "-i", "-", "-c:a", "pcm_s24le", str(dst)],
                          input=np.clip(out, -1, 1).T.astype("<f4").tobytes(), capture_output=True, check=False)
    if proc.returncode != 0:
        dst.unlink(missing_ok=True)
        raise PodcastEditError("ffmpeg could not write the edited file")
    removed = (n - out.shape[1]) / sr
    (dst.parent / (dst.name + ".cuts.json")).write_text(json.dumps(cutlist.to_dict(), indent=2, ensure_ascii=False),
                                                         encoding="utf-8")
    return dst, removed
