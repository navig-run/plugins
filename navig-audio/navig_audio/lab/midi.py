"""A minimal Standard MIDI File writer (format 0, one track) — no dependency.

Enough for slice maps, drum hits and tapped patterns: notes with start/length in seconds at
a given tempo. Every DAW and sampler reads it.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

PPQ = 480
GM_KICK, GM_SNARE, GM_HAT = 36, 38, 42


@dataclass
class Note:
    start_s: float
    length_s: float
    pitch: int
    velocity: int = 100
    channel: int = 0


def _vlq(n: int) -> bytes:
    out = [n & 0x7F]
    n >>= 7
    while n:
        out.append(0x80 | (n & 0x7F))
        n >>= 7
    return bytes(reversed(out))


def to_bytes(notes: list[Note], *, bpm: float, name: str = "navig") -> bytes:
    if bpm <= 0:
        raise ValueError("bpm must be positive")
    ticks_per_s = PPQ * bpm / 60.0
    events: list[tuple[int, int, bytes]] = []  # (tick, order, data) — note-offs before note-ons at one tick
    for n in notes:
        if not 0 <= n.pitch <= 127:
            raise ValueError(f"pitch {n.pitch} is outside 0–127")
        on = int(round(n.start_s * ticks_per_s))
        off = max(on + 1, int(round((n.start_s + n.length_s) * ticks_per_s)))
        vel = max(1, min(127, int(n.velocity)))
        ch = n.channel & 0x0F
        events.append((on, 1, bytes([0x90 | ch, n.pitch, vel])))
        events.append((off, 0, bytes([0x80 | ch, n.pitch, 0])))
    events.sort(key=lambda e: (e[0], e[1]))
    tempo = int(round(60_000_000 / bpm))
    track = bytearray()
    title = name.encode("utf-8")[:120]
    track += _vlq(0) + b"\xff\x03" + _vlq(len(title)) + title
    track += _vlq(0) + b"\xff\x51\x03" + tempo.to_bytes(3, "big")
    track += _vlq(0) + b"\xff\x58\x04\x04\x02\x18\x08"  # 4/4
    last = 0
    for tick, _order, data in events:
        track += _vlq(tick - last) + data
        last = tick
    track += _vlq(0) + b"\xff\x2f\x00"
    header = b"MThd" + struct.pack(">IHHH", 6, 0, 1, PPQ)
    return header + b"MTrk" + struct.pack(">I", len(track)) + bytes(track)


def write(path: Path | str, notes: list[Note], *, bpm: float, name: str = "navig") -> Path:
    p = Path(path)
    p.write_bytes(to_bytes(notes, bpm=bpm, name=name))
    return p


def read_notes(data: bytes) -> list[tuple[int, int, int]]:
    """(tick, pitch, velocity) of every note-on — for tests and quick checks."""
    if data[:4] != b"MThd":
        raise ValueError("not a MIDI file")
    i = 14 + 8
    out, tick, status = [], 0, 0
    while i < len(data):
        delta = 0
        while True:
            b = data[i]
            i += 1
            delta = (delta << 7) | (b & 0x7F)
            if not b & 0x80:
                break
        tick += delta
        b = data[i]
        if b == 0xFF:
            length = data[i + 2]
            i += 3 + length
            continue
        if b & 0x80:
            status = b
            i += 1
        kind = status & 0xF0
        if kind in (0x80, 0x90):
            pitch, vel = data[i], data[i + 1]
            i += 2
            if kind == 0x90 and vel:
                out.append((tick, pitch, vel))
        else:
            i += 1 if kind in (0xC0, 0xD0) else 2
    return out
