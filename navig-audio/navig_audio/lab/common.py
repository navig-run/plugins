"""Shared plumbing for the Audio Lab tools: decode, write, ffmpeg, transcripts, sentences.

Every tool reads its source through :func:`load` (float32, ``(channels, samples)``) and
writes through :func:`save` to a fresh name from :func:`out_name`, so no tool can write
over its input.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np


class LabError(RuntimeError):
    """A tool could not do its job; the message says why."""


def ffmpeg(*args: str, timeout: int = 1800, what: str = "ffmpeg") -> None:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise LabError("ffmpeg is not on PATH")
    proc = subprocess.run([exe, "-hide_banner", "-nostdin", "-y", "-v", "error", *args],  # noqa: S603
                          capture_output=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise LabError(f"{what} failed: {tail[-1] if tail else 'no output'}")


def load(path: Path | str, *, sr: int | None = None, mono: bool = False) -> tuple[np.ndarray, int]:
    """(samples as float32 ``(channels, n)``, sample rate). ``sr``/``mono`` resample/downmix."""
    from navig_audio.enhance.analysis import AnalyzeError, decode, probe

    p = Path(path)
    if not p.is_file():
        raise LabError(f"no such file: {p}")
    try:
        info = probe(p)
        rate = int(sr or info["sample_rate"])
        ch = 1 if mono else int(info["channels"])
        return decode(p, rate, ch).astype(np.float32), rate
    except AnalyzeError as exc:
        raise LabError(str(exc)) from exc


def to_mono(x: np.ndarray) -> np.ndarray:
    return x.mean(axis=0) if x.ndim == 2 else x


def save(x: np.ndarray, sr: int, dst: Path, *, codec: str = "pcm_s24le") -> Path:
    """Write float samples (``(ch, n)`` or ``(n,)``) via ffmpeg; clips to ±1 first."""
    arr = np.atleast_2d(np.asarray(x, dtype=np.float32))
    exe = shutil.which("ffmpeg")
    if not exe:
        raise LabError("ffmpeg is not on PATH")
    dst.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run([exe, "-hide_banner", "-y", "-v", "error", "-f", "f32le", "-ar", str(sr),  # noqa: S603
                           "-ac", str(arr.shape[0]), "-i", "-", "-c:a", codec, str(dst)],
                          input=np.clip(arr, -1, 1).T.astype("<f4").tobytes(), capture_output=True, check=False)
    if proc.returncode != 0:
        dst.unlink(missing_ok=True)
        raise LabError(f"could not write {dst.name}")
    return dst


def out_name(src: Path | str, out_dir: Path | str | None, label: str, ext: str = ".wav") -> Path:
    """``<stem>.<label><ext>`` next to the source (or in ``out_dir``), never an existing file."""
    from navig_audio.enhance.engine import output_name

    s = Path(src)
    d = Path(out_dir) if out_dir else s.parent
    d.mkdir(parents=True, exist_ok=True)
    return output_name(s, d, ext, label)


def db(x: float | np.ndarray, floor: float = -120.0) -> Any:
    return np.maximum(20 * np.log10(np.maximum(np.abs(x), 1e-12)), floor)


def frame_db(mono: np.ndarray, sr: int, frame_s: float = 0.02) -> np.ndarray:
    n = max(1, int(sr * frame_s))
    count = len(mono) // n
    if count == 0:
        return np.array([-120.0])
    fr = mono[: count * n].reshape(count, n)
    return db(np.sqrt((fr.astype(np.float64) ** 2).mean(axis=1)))


def ramp_gain(gain_db_frames: np.ndarray, frame_n: int, n: int, smooth_frames: int = 5) -> np.ndarray:
    """Per-frame gains (dB) → a per-sample linear envelope with smoothed transitions."""
    g = gain_db_frames.astype(np.float64)
    if smooth_frames > 1:
        k = np.ones(smooth_frames) / smooth_frames
        g = np.convolve(np.pad(g, (smooth_frames // 2, smooth_frames - 1 - smooth_frames // 2), mode="edge"), k, "valid")
    centers = (np.arange(len(g)) + 0.5) * frame_n
    env = np.interp(np.arange(n), centers, g, left=g[0], right=g[-1])
    return (10 ** (env / 20)).astype(np.float32)


def phrases_of(mono: np.ndarray, sr: int, *, min_gap_s: float = 0.15, min_phrase_s: float = 0.4) -> list[tuple[float, float]]:
    """Stretches of sound split at gaps of at least ``min_gap_s`` (10 ms frames, 30 dB under the loud part)."""
    lv = frame_db(mono, sr, 0.01)
    loud = lv > np.percentile(lv, 90) - 30
    out, start, quiet = [], None, 0
    for i, v in enumerate(np.append(loud, [False] * int(min_gap_s / 0.01 + 1))):
        if v:
            if start is None:
                start = i
            quiet = 0
        elif start is not None:
            quiet += 1
            if quiet >= int(min_gap_s / 0.01):
                end = i - quiet + 1
                if (end - start) * 0.01 >= min_phrase_s:
                    out.append((start * 0.01, end * 0.01))
                start, quiet = None, 0
    return out



# ── transcripts ──────────────────────────────────────────────────────


@dataclass
class Sentence:
    start: float
    end: float
    text: str
    words: list[dict]


def words(path: Path | str, *, model: str = "small", language: str | None = None) -> tuple[list[dict], str, float]:
    """Local word timestamps (faster-whisper). Errors become :class:`LabError`."""
    from navig_audio.lab.podcast_edit import PodcastEditError, transcribe_words

    try:
        return transcribe_words(Path(path), model=model, language=language)
    except PodcastEditError as exc:
        raise LabError(str(exc)) from exc


def sentences(ws: list[dict], *, gap_s: float = 0.8) -> list[Sentence]:
    """Group words into sentences on end punctuation or a pause longer than ``gap_s``."""
    out: list[Sentence] = []
    cur: list[dict] = []
    for i, w in enumerate(ws):
        cur.append(w)
        nxt = ws[i + 1] if i + 1 < len(ws) else None
        ends = w["word"].rstrip().endswith((".", "?", "!", "…"))
        pause = nxt is not None and nxt["start"] - w["end"] > gap_s
        if ends or pause or nxt is None:
            out.append(Sentence(cur[0]["start"], cur[-1]["end"], " ".join(x["word"] for x in cur).strip(), cur))
            cur = []
    return out


def mmss(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(int(t), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def ask_ai(prompt: str, *, system: str, temperature: float = 0.3) -> str:
    """One LLM call through the navig agent boundary; :class:`LabError` when no AI is set up."""
    from navig_sdk.ai import AIError
    from navig_sdk.ai import generate as llm_generate

    try:
        return llm_generate([{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                            mode="chat", temperature=temperature)
    except AIError as exc:
        raise LabError(f"the AI could not answer: {exc}") from exc


def json_from_ai(text: str) -> Any:
    import json
    import re

    body = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.S).strip()
    try:
        return json.loads(body)
    except ValueError:
        m = re.search(r"[\[{].*[\]}]", body, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except ValueError:
                pass
    raise LabError("the AI's answer was not valid JSON")
