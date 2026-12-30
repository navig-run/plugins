"""Loudness — make generated sound effects sit at one level before they ship.

A provider returns each sfx at whatever loudness it likes: one take of the same
prompt can be -5 LUFS and the next -45. A set of cues that must sit together
(an app's interface sounds, a stream's idents) needs one target. This is the
EBU R128 two-pass ``loudnorm`` recipe:

  1. optionally trim the silent head (providers often pad 50-350 ms),
  2. measure (pass 1, ``print_format=json``),
  3. normalise linearly to ``lufs`` with a ``true_peak`` ceiling (pass 2, the
     measured values fed back so the gain is exact, not dynamic),
  4. a short fade-out, so a trimmed tail never clicks.

Everything is path -> path and needs only ``ffmpeg`` on PATH (no Python audio
dependency). :func:`ffmpeg_available` says whether it is there.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

_JSON_BLOCK = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.S)


@dataclass(frozen=True)
class Loudness:
    """What pass 1 measured (integrated LUFS, true peak dBTP, range LU)."""

    integrated: float
    true_peak: float
    lra: float
    threshold: float
    offset: float


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _require_ffmpeg() -> None:
    if not ffmpeg_available():
        raise RuntimeError("ffmpeg and ffprobe are required on PATH (e.g. scoop install ffmpeg)")


def parse_measurement(stderr: str) -> Loudness:
    """The JSON block ``loudnorm=print_format=json`` writes to stderr."""
    m = _JSON_BLOCK.search(stderr)
    if not m:
        raise ValueError("ffmpeg printed no loudnorm measurement (is the input audio?)")
    d = json.loads(m.group(0))
    return Loudness(
        integrated=float(d["input_i"]),
        true_peak=float(d["input_tp"]),
        lra=float(d["input_lra"]),
        threshold=float(d["input_thresh"]),
        offset=float(d["target_offset"]),
    )


def _trim_filter(trim: bool) -> str:
    return "silenceremove=start_periods=1:start_threshold=-50dB," if trim else ""


def measure(path: Path | str, *, lufs: float = -23.0, true_peak: float = -2.0, trim: bool = False) -> Loudness:
    """Pass 1 — the file's loudness as ffmpeg's loudnorm sees it."""
    _require_ffmpeg()
    af = f"{_trim_filter(trim)}loudnorm=I={lufs}:TP={true_peak}:LRA=11:print_format=json"
    run = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", af, "-f", "null", "-"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if run.returncode != 0:
        raise RuntimeError(f"ffmpeg could not read {path}: {run.stderr.strip()[-300:]}")
    m = parse_measurement(run.stderr)
    if m.integrated == float("-inf"):
        # Nothing above the gate: there is no level to move to the target, and
        # pass 2 would choke on -inf with an unreadable range error.
        raise ValueError(f"{path} is silent (no loudness above -70 LUFS)")
    return m


def duration_s(path: Path | str) -> float:
    _require_ffmpeg()
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return float(out)


def pass2_filter(m: Loudness, *, lufs: float, true_peak: float, trim: bool, fade_start: float | None,
                 fade_ms: int) -> str:
    """The pass-2 filter chain: exact linear gain from the pass-1 numbers."""
    chain = (
        f"{_trim_filter(trim)}loudnorm=I={lufs}:TP={true_peak}:LRA=11"
        f":measured_I={m.integrated}:measured_TP={m.true_peak}:measured_LRA={m.lra}"
        f":measured_thresh={m.threshold}:offset={m.offset}:linear=true"
    )
    if fade_start is not None and fade_ms > 0:
        chain += f",afade=t=out:st={max(0.0, fade_start):.3f}:d={fade_ms / 1000:.3f}"
    return chain + ",aresample=44100"


def normalize(
    src: Path | str,
    dst: Path | str,
    *,
    lufs: float = -23.0,
    true_peak: float = -2.0,
    trim: bool = True,
    fade_ms: int = 150,
    mono: bool = True,
    bitrate: str = "96k",
) -> Loudness:
    """Two-pass loudnorm ``src`` -> ``dst`` (format from ``dst``'s suffix). Returns pass 1."""
    _require_ffmpeg()
    src, dst = Path(src), Path(dst)
    if src.resolve() == dst.resolve():
        raise ValueError("write to a new file: the source is kept as provenance")
    m = measure(src, lufs=lufs, true_peak=true_peak, trim=trim)
    fade_start = None
    if fade_ms > 0:
        # The fade sits at the END of the trimmed signal; the head trim makes the
        # output shorter than the source, so measure what pass 2 will see.
        length = duration_s(src)
        if trim:
            head = _leading_silence_s(src)
            length = max(0.0, length - head)
        fade_start = length - fade_ms / 1000
    af = pass2_filter(m, lufs=lufs, true_peak=true_peak, trim=trim, fade_start=fade_start, fade_ms=fade_ms)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-af", af]
    if mono:
        cmd += ["-ac", "1"]
    if dst.suffix.lower() == ".mp3":
        cmd += ["-c:a", "libmp3lame", "-b:a", bitrate]
    dst.parent.mkdir(parents=True, exist_ok=True)
    run = subprocess.run(
        [*cmd, str(dst)], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if run.returncode != 0:
        raise RuntimeError(f"ffmpeg could not write {dst}: {run.stderr.strip()[-300:]}")
    return m


def _leading_silence_s(path: Path) -> float:
    run = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af",
         "silencedetect=n=-50dB:d=0.01", "-f", "null", "-"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    # Only a silence that starts at 0 is a head; the first silence_end closes it.
    starts = re.findall(r"silence_start: (-?[\d.]+)", run.stderr)
    ends = re.findall(r"silence_end: ([\d.]+)", run.stderr)
    if starts and ends and float(starts[0]) <= 0.001:
        return float(ends[0])
    return 0.0
