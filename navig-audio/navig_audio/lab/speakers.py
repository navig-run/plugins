"""Level each guest: find who speaks when, then bring every speaker to the same loudness.

Who-speaks-when comes from ElevenLabs Scribe when the run allows cloud (it uploads the
episode; accurate). Without it, a local guess: each sentence gets a voice fingerprint
(spectral envelope + median pitch) and the fingerprints are clustered. The local result
is labelled approximate — close voices or more than three speakers confuse it.

Levelling is a smooth gain envelope (150 ms transitions, never inside a word) toward the
loudness of the median speaker, capped at ±12 dB, then a true-peak limiter (-1 dBTP,
latency-compensated so nothing shifts).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from navig_audio.lab.common import LabError, ffmpeg, load, out_name, ramp_gain, save, to_mono

MAX_GAIN_DB = 12.0
RAMP_S = 0.15
N_MELS = 24


@dataclass
class Turn:
    speaker: str
    start: float
    end: float


@dataclass
class SpeakerLevel:
    speaker: str
    talk_s: float
    lufs_before: float
    gain_db: float
    lufs_after: float | None = None


@dataclass
class LevelResult:
    source: str
    method: str  # scribe · local (approximate) · given
    speakers: list[SpeakerLevel]
    turns: list[Turn] = field(default_factory=list)
    output: str | None = None
    target_lufs: float | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["turns"] = d["turns"][:500]
        return d


# ── who speaks when ──────────────────────────────────────────────────


def turns_from_scribe(payload: dict[str, Any]) -> list[Turn]:
    out: list[Turn] = []
    for w in payload.get("words") or []:
        if w.get("type", "word") != "word" or w.get("start") is None:
            continue
        spk = str(w.get("speaker_id") or "speaker_0")
        s, e = float(w["start"]), float(w.get("end") or w["start"])
        if out and out[-1].speaker == spk and s - out[-1].end < 1.0:
            out[-1].end = e
        else:
            out.append(Turn(spk, s, e))
    return out


def diarize_cloud(path: Path, *, num_speakers: int | None = None) -> list[Turn]:
    from navig_generate.tools.audio_generation import AudioGenerationConfig, AudioGenerator

    async def go() -> dict[str, Any]:
        gen = AudioGenerator(AudioGenerationConfig(save_locally=False))
        try:
            return await gen.transcribe(path, diarize=True, num_speakers=num_speakers)
        finally:
            await gen.close()

    try:
        return turns_from_scribe(asyncio.run(go()))
    except Exception as exc:  # noqa: BLE001 — any provider failure becomes one clear message
        raise LabError(f"cloud diarization failed: {exc}") from exc


def _mel_bank(sr: int, n_fft: int) -> np.ndarray:
    def hz2mel(f): return 2595 * np.log10(1 + f / 700)
    def mel2hz(m): return 700 * (10 ** (m / 2595) - 1)

    pts = mel2hz(np.linspace(hz2mel(80), hz2mel(min(7600, sr / 2 - 100)), N_MELS + 2))
    bins = np.floor((n_fft + 1) * pts / sr).astype(int)
    fb = np.zeros((N_MELS, n_fft // 2 + 1))
    for m in range(1, N_MELS + 1):
        a, b, c = bins[m - 1], bins[m], bins[m + 1]
        if b > a:
            fb[m - 1, a:b] = (np.arange(a, b) - a) / (b - a)
        if c > b:
            fb[m - 1, b:c] = (c - np.arange(b, c)) / (c - b)
    return fb


def voice_print(seg: np.ndarray, sr: int) -> np.ndarray | None:
    from navig_audio.lab.pitch import median_f0

    if len(seg) < sr * 0.4:
        return None
    n_fft, hop = 1024, 256
    count = 1 + (len(seg) - n_fft) // hop
    idx = np.arange(n_fft)[None, :] + hop * np.arange(count)[:, None]
    spec = np.abs(np.fft.rfft(seg[idx] * np.hanning(n_fft), axis=1)) ** 2
    loud = spec.sum(1) > np.percentile(spec.sum(1), 40)
    if loud.sum() < 4:
        return None
    mel = np.log(spec[loud] @ _mel_bank(sr, n_fft).T + 1e-10)
    mel -= mel.mean(1, keepdims=True)  # envelope shape, not loudness
    f0 = median_f0(seg, sr) or 0.0
    return np.concatenate([mel.mean(0), [np.log(f0 + 1)]])


def _kmeans(x: np.ndarray, k: int, seed: int = 0, iters: int = 50) -> np.ndarray:
    rng = np.random.default_rng(seed)
    centers = x[[int(rng.integers(len(x)))]]
    for _ in range(1, k):  # k-means++ seeding
        d = np.min(((x[:, None] - centers[None]) ** 2).sum(-1), axis=1)
        centers = np.vstack([centers, x[int(rng.choice(len(x), p=d / d.sum()))]]) if d.sum() > 0 else np.vstack([centers, x[0]])
    lab = np.zeros(len(x), int)
    for _ in range(iters):
        lab = np.argmin(((x[:, None] - centers[None]) ** 2).sum(-1), axis=1)
        new = np.array([x[lab == j].mean(0) if (lab == j).any() else centers[j] for j in range(k)])
        if np.allclose(new, centers):
            break
        centers = new
    return lab


def _silhouette(x: np.ndarray, lab: np.ndarray) -> float:
    if len(set(lab)) < 2:
        return -1.0
    d = np.sqrt(((x[:, None] - x[None]) ** 2).sum(-1))
    s = []
    for i in range(len(x)):
        same = lab == lab[i]
        a = d[i, same].sum() / max(same.sum() - 1, 1)
        b = min(d[i, lab == j].mean() for j in set(lab) if j != lab[i])
        s.append((b - a) / max(a, b, 1e-9))
    return float(np.mean(s))


def diarize_local(mono: np.ndarray, sr: int, segments: list[tuple[float, float]], *,
                  num_speakers: int | None = None, max_speakers: int = 4) -> list[Turn]:
    prints, keep = [], []
    for a, b in segments:
        v = voice_print(mono[int(a * sr): int(b * sr)], sr)
        if v is not None:
            prints.append(v)
            keep.append((a, b))
    if not prints:
        return []
    x = np.vstack(prints)
    x = (x - x.mean(0)) / (x.std(0) + 1e-6)
    # Weight AFTER standardising (before, the scaling cancels): pitch is the strongest single
    # cue between two voices, worth as much as the whole spectral envelope.
    x[:, -1] *= np.sqrt(x.shape[1] - 1)
    if num_speakers:
        lab = _kmeans(x, min(num_speakers, len(x)))
    else:
        lab, best = np.zeros(len(x), int), 0.12  # below this, one speaker is the honest answer
        for k in range(2, min(max_speakers, len(x) - 1) + 1):
            cand = _kmeans(x, k)
            sc = _silhouette(x, cand)
            if sc > best:
                lab, best = cand, sc
    order = {old: new for new, old in enumerate(dict.fromkeys(lab))}  # speaker_0 talks first
    return merge_turns([Turn(f"speaker_{order[lb]}", a, b) for (a, b), lb in zip(keep, lab)])


def speech_segments(mono: np.ndarray, sr: int, *, max_s: float = 3.0) -> list[tuple[float, float]]:
    """Stretches of speech split at the audio's own pauses (not at punctuation, which can
    run across a change of speaker), cut into pieces of at most ``max_s`` seconds."""
    from navig_audio.lab.common import phrases_of

    out = []
    for a, b in phrases_of(mono, sr, min_gap_s=0.25, min_phrase_s=0.4):
        k = max(1, int(np.ceil((b - a) / max_s)))
        step = (b - a) / k
        out += [(a + i * step, a + (i + 1) * step) for i in range(k)]
    return out


def merge_turns(turns: list[Turn], gap_s: float = 0.6) -> list[Turn]:
    out: list[Turn] = []
    for t in sorted(turns, key=lambda t: t.start):
        if out and out[-1].speaker == t.speaker and t.start - out[-1].end <= gap_s:
            out[-1].end = t.end
        else:
            out.append(Turn(t.speaker, t.start, t.end))
    return out


# ── levelling ────────────────────────────────────────────────────────


def _lufs_of(x: np.ndarray, sr: int, spans: list[tuple[float, float]]) -> float:
    from navig_audio.mastering.loudness import LoudnessError, measure

    parts = [x[:, int(a * sr): int(b * sr)] for a, b in spans if b - a > 0.05]
    if not parts:
        return float("-inf")
    joined = np.concatenate(parts, axis=1)
    if joined.shape[1] < sr * 0.4:  # the R128 gate needs 400 ms
        joined = np.tile(joined, (1, int(np.ceil(sr * 0.5 / joined.shape[1]))))
    with tempfile.TemporaryDirectory(prefix="navig-spk-") as td:
        p = save(joined, sr, Path(td) / "s.wav")
        try:
            return float(measure(p).lufs)
        except LoudnessError:
            return float("-inf")


def level_speakers(src: Path | str, *, allow_cloud: bool = False, turns: list[Turn] | None = None,
                   num_speakers: int | None = None, target_lufs: float | None = None, out_dir: Path | str | None = None,
                   model: str = "small") -> LevelResult:
    path = Path(src)
    x, sr = load(path)
    mono = to_mono(x)
    if turns is not None:
        method = "given"
    elif allow_cloud:
        turns, method = diarize_cloud(path, num_speakers=num_speakers), "scribe"
    else:
        segs = speech_segments(mono, sr)
        turns, method = diarize_local(mono, sr, segs, num_speakers=num_speakers), "local (approximate)"
    if not turns:
        raise LabError("no speech turns found — nothing to level")
    by: dict[str, list[tuple[float, float]]] = {}
    for t in turns:
        by.setdefault(t.speaker, []).append((t.start, t.end))
    levels = {spk: _lufs_of(x, sr, spans) for spk, spans in by.items()}
    finite = [v for v in levels.values() if np.isfinite(v)]
    if not finite:
        raise LabError("every speaker measured silent")
    target = float(target_lufs) if target_lufs is not None else float(np.median(finite))
    gains = {spk: float(np.clip(target - v, -MAX_GAIN_DB, MAX_GAIN_DB)) if np.isfinite(v) else 0.0
             for spk, v in levels.items()}
    frame_n = int(sr * 0.01)
    nframes = x.shape[1] // frame_n + 1
    g = np.full(nframes, np.nan)
    for t in sorted(turns, key=lambda t: t.start):
        g[int(t.start * 100): int(t.end * 100) + 1] = gains[t.speaker]
    # Between turns, hold the previous speaker's gain (no pumping in pauses).
    last = gains[turns[0].speaker]
    for i in range(nframes):
        if np.isnan(g[i]):
            g[i] = last
        else:
            last = g[i]
    env = ramp_gain(g, frame_n, x.shape[1], smooth_frames=int(RAMP_S * 100))
    y = x * env[None, :]
    with tempfile.TemporaryDirectory(prefix="navig-level-") as td:
        raw = save(y, sr, Path(td) / "raw.wav", codec="pcm_f32le")
        dst = out_name(path, out_dir, "leveled")
        ffmpeg("-i", str(raw), "-af", "alimiter=limit=0.891:attack=5:release=50:latency=1:level=disabled",
               "-c:a", "pcm_s24le", str(dst), what="limiting")
    yo, _ = load(dst)
    rows = [SpeakerLevel(spk, round(sum(b - a for a, b in by[spk]), 1), round(levels[spk], 1), round(gains[spk], 1),
                         round(_lufs_of(yo, sr, by[spk]), 1)) for spk in sorted(by)]
    res = LevelResult(str(path), method, rows, sorted(turns, key=lambda t: t.start), str(dst), round(target, 1))
    (dst.parent / (dst.name + ".json")).write_text(json.dumps(res.to_dict(), indent=2), encoding="utf-8")
    return res
