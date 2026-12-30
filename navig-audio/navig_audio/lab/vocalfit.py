"""Beat-to-vocal fit: does the vocal sit in the beat's tempo and key, and how far off is it?

Both files are measured the same way (``navig_generate.media.tonality.profile``: tempo from
the onset envelope, key by Krumhansl–Schmuckler on the chroma). The gap is reported as a
tempo ratio (half/double time counted as a match) and the smallest pitch move, in semitones,
that puts the vocal's key on the beat's key or its relative. ``fix`` writes a copy of the
beat (or the vocal) moved by that much — pitch with formants kept, tempo without pitch change.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from navig_audio.lab.common import LabError, ffmpeg, out_name

NOTES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
_ALIASES = {"Db": "C#", "Eb": "D#", "Gb": "F#", "Ab": "G#", "Bb": "A#"}


@dataclass
class FitReport:
    vocal: str
    beat: str
    vocal_bpm: float
    beat_bpm: float
    tempo_ratio: float  # vocal / beat, folded to half/double time
    vocal_key: str
    beat_key: str
    key_confidence: float
    semitones: int  # move the BEAT by this to match the vocal (or the vocal by -this)
    verdict: str  # in-key-and-tempo · tempo-off · key-off · both-off
    output: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _pc(name: str) -> int:
    n = _ALIASES.get(name, name)
    if n not in NOTES:
        raise LabError(f"unknown note {name!r}")
    return NOTES.index(n)


def key_shift(src_tonic: str, src_mode: str, dst_tonic: str, dst_mode: str) -> int:
    """Smallest move (-6..+6 semitones) that puts the source key on the destination key or its relative."""
    s = _pc(src_tonic)
    targets = [_pc(dst_tonic)]
    if src_mode != dst_mode:  # A minor and C major share their notes: the relative is a match too
        targets.append((_pc(dst_tonic) + (3 if dst_mode == "minor" else -3)) % 12)
    best = None
    for t in targets:
        d = (t - s) % 12
        d = d - 12 if d > 6 else d
        if best is None or abs(d) < abs(best):
            best = d
    return int(best or 0)


def chroma_shift(beat: list[float], vocal: list[float], *, bass_shift: int | None = None) -> tuple[int, bool] | None:
    """(semitones to move the beat onto the vocal, confident?) from the two pitch-class profiles.

    Diatonic material lines up almost as well a whole tone away (measured: 0.188 vs 0.186), so a
    near tie is broken by how far the bass root moved; the answer is "confident" only when the
    chroma and the bass agree or the chroma wins clearly.
    """
    import numpy as np

    b, v = np.asarray(beat, dtype=float), np.asarray(vocal, dtype=float)
    if b.size != 12 or v.size != 12 or not b.any() or not v.any():
        return None
    b, v = b - b.mean(), v - v.mean()
    scores = {k: float(np.dot(np.roll(b, k), v)) for k in range(-5, 7)}
    best = max(scores, key=scores.get)
    top = scores[best]
    if bass_shift is not None and bass_shift != best and scores.get(bass_shift, -1e9) >= 0.85 * top > 0:
        return bass_shift, True
    runner = max((sc for k, sc in scores.items() if k != best), default=0.0)
    return best, (bass_shift == best) or runner < 0.85 * top


def _bass_shift(beat_root: str | None, vocal_root: str | None) -> int | None:
    if not beat_root or not vocal_root:
        return None
    d = (_pc(vocal_root) - _pc(beat_root)) % 12
    return d - 12 if d > 6 else d


def _chroma(path: Path, lo: float = 80.0, hi: float = 2000.0):
    """Whole-file pitch-class profile of the harmonic range (C first)."""
    import numpy as np

    from navig_audio.lab.common import load

    x, sr = load(path, sr=22050, mono=True)
    n = 8192
    if x.shape[1] < n:
        return [0.0] * 12
    fr = x[0, : x.shape[1] // n * n].reshape(-1, n) * np.hanning(n)
    mag = np.abs(np.fft.rfft(fr, axis=1)).mean(0)
    f = np.fft.rfftfreq(n, 1 / sr)
    ok = (f > lo) & (f < hi)
    pcs = (np.round(12 * np.log2(f[ok] / 440.0)).astype(int) + 9) % 12
    c = np.zeros(12)
    np.add.at(c, pcs, mag[ok])
    return list(c / (c.max() + 1e-12))


def fold_ratio(r: float) -> float:
    while r > 1.5:
        r /= 2
    while r < 0.75:
        r *= 2
    return r


def fit(vocal: Path | str, beat: Path | str, *, fix: str | None = None, out_dir: Path | str | None = None,
        vocal_bpm: float | None = None, beat_bpm: float | None = None) -> FitReport:
    from navig_generate.media.beats import BeatError
    from navig_generate.media.tonality import profile

    try:
        pv, pb = profile(Path(vocal), bpm=vocal_bpm), profile(Path(beat), bpm=beat_bpm)
    except BeatError as exc:
        raise LabError(str(exc)) from exc
    ratio = fold_ratio(pv.bpm / pb.bpm) if pb.bpm else 1.0
    # The move comes from lining the two chroma profiles up, not from the two key names: a key
    # guess on a short loop can land on the dominant or the relative, a chroma shift cannot.
    got = chroma_shift(_chroma(Path(beat)), _chroma(Path(vocal)), bass_shift=_bass_shift(pb.key.bass_root, pv.key.bass_root))
    if got is None:
        semis, confident = key_shift(pb.key.tonic, pb.key.mode, pv.key.tonic, pv.key.mode), False
    else:
        semis, confident = got
    tempo_ok, key_ok = abs(ratio - 1) <= 0.02, semis == 0
    verdict = ("in-key-and-tempo" if tempo_ok and key_ok else "tempo-off" if key_ok else "key-off" if tempo_ok else "both-off")
    # A confident shift names the vocal's key from the beat's: a key guess on its own can land on
    # the dominant ("E major" for a B minor part) and contradict the move it is shown next to.
    vocal_key = (f"{NOTES[(_pc(pb.key.tonic) + semis) % 12]} {pb.key.mode}" if confident and got is not None
                 else f"{pv.key.tonic} {pv.key.mode}")
    rep = FitReport(str(vocal), str(beat), round(pv.bpm, 1), round(pb.bpm, 1), round(ratio, 4),
                    vocal_key, f"{pb.key.tonic} {pb.key.mode}",
                    round(min(pv.key.confidence, pb.key.confidence), 2) if confident else 0.0, semis, verdict)
    if fix and verdict != "in-key-and-tempo":
        if fix not in ("beat", "vocal"):
            raise LabError("fix is 'beat' or 'vocal'")
        target = Path(beat if fix == "beat" else vocal)
        pitch = 2 ** ((semis if fix == "beat" else -semis) / 12)
        tempo = ratio if fix == "beat" else 1 / ratio
        dst = out_name(target, out_dir, f"fit-{fix}")
        ffmpeg("-i", str(target), "-af", f"rubberband=pitch={pitch:.6f}:tempo={tempo:.6f}:formant=preserved",
               "-c:a", "pcm_s24le", str(dst), what="moving pitch and tempo")
        rep.output = str(dst)
    return rep
