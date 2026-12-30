"""Re-record one word: replace a wrong name or number in the speaker's own (cloned) voice.

1. The word is found in the local transcript (by time with ``at`` or by text with ``word``).
2. ElevenLabs speaks the replacement in a voice cloned from this recording — or in a voice
   you name — with the words around it as context, so the intonation fits the sentence.
3. The new word is trimmed, matched to the original word's level and the room's tone is laid
   under it, then spliced in with 15 ms crossfades.

Cloning a voice needs the speaker's consent: the run must say ``own_voice=True`` (the CLI's
``--own-voice``) and ``allow_cloud=True``. The replaced span is recorded in the sidecar as
AI-generated.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from navig_audio.lab.common import LabError, frame_db, load, out_name, save, to_mono, words

CONTEXT_WORDS = 10
CLONE_SAMPLE_S = 90.0
XFADE_S = 0.015


class VoiceProvider(Protocol):
    async def clone(self, name: str, samples: list[Path]) -> str: ...
    async def speak(self, text: str, voice_id: str, previous_text: str, next_text: str) -> bytes: ...
    async def delete(self, voice_id: str) -> None: ...


class ElevenLabsVoice:
    async def _gen(self):
        from navig_generate.tools.audio_generation import AudioGenerationConfig, AudioGenerator

        return AudioGenerator(AudioGenerationConfig(save_locally=False))

    async def clone(self, name: str, samples: list[Path]) -> str:
        gen = await self._gen()
        try:
            payload = await gen.create_instant_voice_clone(name, samples, remove_background_noise=True)
        finally:
            await gen.close()
        vid = payload.get("voice_id") if isinstance(payload, dict) else None
        if not vid:
            raise LabError("voice cloning returned no voice id")
        return str(vid)

    async def speak(self, text: str, voice_id: str, previous_text: str, next_text: str) -> bytes:
        gen = await self._gen()
        try:
            res = await gen.generate(text, kind="tts", voice_id=voice_id, save=False,
                                     previous_text=previous_text or None, next_text=next_text or None)
        finally:
            await gen.close()
        return res.audio or b""

    async def delete(self, voice_id: str) -> None:
        gen = await self._gen()
        try:
            await gen.delete_voice(voice_id)
        finally:
            await gen.close()


@dataclass
class FixResult:
    source: str
    output: str
    replaced: str
    said: str
    start: float
    end: float
    voice: str
    cloned: bool
    level_match_db: float
    clone_sample_s: float = 0.0
    voice_kept: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "generated_span": [self.start, self.end]}


def _spellings(token: str) -> set[str]:
    """A word and its other spelling: transcripts write "forty" as "40" and the reverse."""
    t = token.strip().lower().strip(".,!?;:\"'«»“”")
    out = {t}
    try:
        from num2words import num2words

        if t.replace(".", "", 1).isdigit():
            out.add(num2words(float(t) if "." in t else int(t)).replace("-", " "))
    except (ImportError, ValueError, OverflowError):
        pass
    out |= {k for k, v in _WORD_NUMBERS.items() if v == t}
    if t in _WORD_NUMBERS:
        out.add(_WORD_NUMBERS[t])
    return {o for o in out if o}


_WORD_NUMBERS = {w: str(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen twenty".split())}
_WORD_NUMBERS.update({w: str(10 * i) for i, w in enumerate("x x twenty thirty forty fifty sixty seventy eighty ninety".split()) if i >= 2})
_WORD_NUMBERS["hundred"] = "100"


def find_word(ws: list[dict], *, at: float | None = None, word: str | None = None) -> int:
    if at is not None:
        hits = [i for i, w in enumerate(ws) if w["start"] - 0.05 <= at <= w["end"] + 0.05]
        if not hits:
            near = min(range(len(ws)), key=lambda i: abs(ws[i]["start"] - at)) if ws else None
            if near is None:
                raise LabError("no words in the transcript")
            return near
        return hits[0]
    if word:
        wanted = _spellings(word)
        for i, w in enumerate(ws):
            if _spellings(w["word"]) & wanted:
                return i
        raise LabError(f"the word {word!r} is not in the transcript")
    raise LabError("say which word: by time (--at) or by text (--word)")


def speaker_sample(x: np.ndarray, sr: int, at: float, *, limit_s: float = CLONE_SAMPLE_S) -> np.ndarray:
    """Up to ``limit_s`` of the voice that speaks at ``at`` — only that speaker's turns.

    Cloning from a stretch with two people in it would blend them into one voice.
    """
    from navig_audio.lab.speakers import diarize_local, speech_segments

    mono = to_mono(x)
    turns = diarize_local(mono, sr, speech_segments(mono, sr))
    who = next((t.speaker for t in turns if t.start - 0.3 <= at <= t.end + 0.3), None)
    spans = [(t.start, t.end) for t in turns if t.speaker == who] if who else []
    if not spans:
        return x[:, : int(limit_s * sr)]
    parts, total = [], 0
    for a, b in spans:
        seg = x[:, int(a * sr): int(b * sr)]
        parts.append(seg)
        total += seg.shape[1]
        if total >= limit_s * sr:
            break
    return np.concatenate(parts, axis=1)[:, : int(limit_s * sr)]


def _trim(y: np.ndarray, sr: int) -> np.ndarray:
    lv = frame_db(to_mono(y), sr, 0.005)
    alive = np.nonzero(lv > lv.max() - 40)[0]
    if alive.size == 0:
        raise LabError("the generated word is silent")
    a, b = max(0, alive[0] - 2), min(len(lv), alive[-1] + 3)
    return y[:, int(a * 0.005 * sr): int(b * 0.005 * sr)]


def fix_word(src: Path | str, say: str, *, at: float | None = None, word: str | None = None, voice_id: str | None = None,
             own_voice: bool = False, allow_cloud: bool = False, out_dir: Path | str | None = None, keep_voice: bool = False,
             provider: VoiceProvider | None = None, word_list: list[dict] | None = None, model: str = "small") -> FixResult:
    if not allow_cloud:
        raise LabError("re-speaking a word uses ElevenLabs (billed, uploads voice samples) — allow cloud processing")
    if voice_id is None and not own_voice:
        raise LabError("cloning the speaker's voice needs their consent — pass --own-voice, or name a --voice")
    path = Path(src)
    if not say.strip():
        raise LabError("nothing to say — give the replacement text")
    ws = word_list if word_list is not None else words(path, model=model)[0]
    i = find_word(ws, at=at, word=word)
    w = ws[i]
    prev = " ".join(x["word"] for x in ws[max(0, i - CONTEXT_WORDS):i])
    nxt = " ".join(x["word"] for x in ws[i + 1:i + 1 + CONTEXT_WORDS])
    x, sr = load(path)
    prov = provider or ElevenLabsVoice()
    cloned = False
    with tempfile.TemporaryDirectory(prefix="navig-fixword-") as td:
        tmp = Path(td)
        vid = voice_id
        sample_s = 0.0
        if vid is None:
            sample_x = speaker_sample(x, sr, (w["start"] + w["end"]) / 2)
            sample_s = sample_x.shape[1] / sr
            sample = save(sample_x, sr, tmp / "sample.wav", codec="pcm_s16le")
            vid = asyncio.run(prov.clone(f"navig-fixword-{path.stem}"[:40], [sample]))
            cloned = True
        try:
            blob = asyncio.run(prov.speak(say.strip(), vid, prev, nxt))
        finally:
            if cloned and not keep_voice:
                asyncio.run(prov.delete(vid))  # a one-off clone does not stay in the account
        if not blob:
            raise LabError("the voice service returned no audio")
        (tmp / "new.bin").write_bytes(blob)
        y, _ = load(tmp / "new.bin", sr=sr)
    if y.shape[0] != x.shape[0]:
        y = np.repeat(to_mono(y)[None], x.shape[0], axis=0)
    y = _trim(y, sr)
    a, b = int(w["start"] * sr), int(w["end"] * sr)
    orig = x[:, a:b]

    def rms(v: np.ndarray) -> float:
        return float(np.sqrt(np.mean(v.astype(np.float64) ** 2)) + 1e-9)

    gain_db = float(np.clip(20 * np.log10(rms(orig) / rms(y)), -24, 24))
    y = y * 10 ** (gain_db / 20)
    try:
        from navig_audio.lab.roomtone import extract

        room = extract(x, sr, seconds=y.shape[1] / sr + 0.1)[:, : y.shape[1]]
        y = y + room
    except LabError:
        pass  # a gated recording has no room tone to lay under
    xf = int(XFADE_S * sr)
    t = np.linspace(0, np.pi / 2, xf)
    fin, fout = np.sin(t) ** 2, np.cos(t) ** 2
    head, tail = x[:, :a].copy(), x[:, b:].copy()
    if head.shape[1] >= xf and y.shape[1] > 2 * xf:
        y[:, :xf] = head[:, -xf:] * fout + y[:, :xf] * fin
        head = head[:, :-xf]
    if tail.shape[1] >= xf and y.shape[1] > 2 * xf:
        y[:, -xf:] = y[:, -xf:] * fout + tail[:, :xf] * fin
        tail = tail[:, xf:]
    out = np.concatenate([head, y, tail], axis=1)
    dst = out_name(path, out_dir, "fixed")
    save(out, sr, dst)
    start = len(head[0]) / sr
    res = FixResult(str(path), str(dst), w["word"], say.strip(), round(start, 3), round(start + y.shape[1] / sr, 3),
                    vid, cloned, round(gain_db, 1), round(sample_s, 1), not cloned or keep_voice)
    (dst.parent / (dst.name + ".json")).write_text(
        json.dumps({**res.to_dict(), "note": "The span is AI-generated speech in the speaker's cloned voice."}, indent=2),
        encoding="utf-8")
    return res
