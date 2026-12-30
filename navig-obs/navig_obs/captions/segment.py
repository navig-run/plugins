"""Cut a live microphone into phrases: energy gate with an adaptive noise floor.

Pure and stateful (no audio I/O), so it is tested with synthetic frames. Feed
it 16 kHz mono int16 frames; it returns a finished phrase (int16 bytes) when
the speaker pauses, or when a phrase grows past ``max_s`` (long monologues
still get captions every few seconds instead of one wall of text at the end).

Why not a neural VAD here: a headset mic in a quiet room is the easy case,
an energy gate costs nothing per frame, and Whisper's own Silero VAD
(``vad_filter=True``) still cleans each phrase before it is translated.
"""

from __future__ import annotations

import array
import math
from dataclasses import dataclass, field

RATE = 16000


def rms(frame: bytes) -> float:
    a = array.array("h", frame)
    if not a:
        return 0.0
    return math.sqrt(sum(x * x for x in a) / len(a))


@dataclass
class Segmenter:
    frame_ms: int = 30
    start_frames: int = 3  # this many loud frames in a row open a phrase
    end_silence_ms: int = 550  # this much quiet closes it
    min_s: float = 0.6  # shorter "phrases" are coughs and clicks
    max_s: float = 6.0  # cut long speech so captions keep coming
    pre_roll_ms: int = 240  # keep the start of the first syllable
    floor_min: float = 120.0  # absolute minimum gate (int16 RMS)
    gate_ratio: float = 3.0  # speech = this many times the noise floor
    noise: float = 200.0
    _voiced: list[bytes] = field(default_factory=list)
    _pre: list[bytes] = field(default_factory=list)
    _loud_run: int = 0
    _quiet_ms: int = 0
    _in_speech: bool = False

    @property
    def gate(self) -> float:
        return max(self.floor_min, self.noise * self.gate_ratio)

    def reset(self) -> None:
        self._voiced, self._pre = [], []
        self._loud_run = self._quiet_ms = 0
        self._in_speech = False

    def feed(self, frame: bytes) -> bytes | None:
        level = rms(frame)
        loud = level > self.gate
        if not self._in_speech:
            # Learn the room only while nobody speaks (slow, so speech never
            # drags the floor up).
            if not loud:
                self.noise = 0.95 * self.noise + 0.05 * level
            self._pre.append(frame)
            keep = max(1, self.pre_roll_ms // self.frame_ms)
            self._pre = self._pre[-keep:]
            self._loud_run = self._loud_run + 1 if loud else 0
            if self._loud_run >= self.start_frames:
                self._in_speech = True
                self._voiced = list(self._pre)
                self._quiet_ms = 0
            return None
        self._voiced.append(frame)
        self._quiet_ms = 0 if loud else self._quiet_ms + self.frame_ms
        length_s = len(self._voiced) * self.frame_ms / 1000
        if self._quiet_ms >= self.end_silence_ms or length_s >= self.max_s:
            phrase = b"".join(self._voiced)
            ended_by_cut = self._quiet_ms < self.end_silence_ms
            self.reset()
            # A forced cut mid-sentence keeps listening as speech.
            if ended_by_cut:
                self._in_speech = True
            spoken_s = length_s - (0 if ended_by_cut else self.end_silence_ms / 1000)
            return phrase if spoken_s >= self.min_s else None
        return None
