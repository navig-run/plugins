"""Shared plumbing for the video tools: probe, run ffmpeg, frames in/out, safe output names.

Audio work (transcripts, cut lists, loudness) comes from navig-audio's lab, which the
``render`` extra installs; this module keeps only what is about pictures.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import numpy as np


class VideoLabError(RuntimeError):
    """A video tool could not do its job; the message says why."""


@dataclass
class VideoInfo:
    width: int
    height: int
    fps: float
    duration: float
    has_audio: bool
    vcodec: str
    acodec: str | None
    pix_fmt: str
    sample_rate: int | None = None   # the first audio stream's, when there is one


def _exe(name: str) -> str:
    exe = shutil.which(name)
    if not exe:
        raise VideoLabError(f"{name} is not on PATH")
    return exe


def ffmpeg(*args: str, timeout: int = 3600, what: str = "ffmpeg") -> None:
    proc = subprocess.run([_exe("ffmpeg"), "-hide_banner", "-nostdin", "-y", "-v", "error", *args],  # noqa: S603
                          capture_output=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise VideoLabError(f"{what} failed: {tail[-1] if tail else 'no output'}")


def probe(path: Path | str) -> VideoInfo:
    p = Path(path)
    if not p.is_file():
        raise VideoLabError(f"no such file: {p}")
    out = subprocess.run([_exe("ffprobe"), "-v", "error", "-show_entries",  # noqa: S603
                          "format=duration:stream=codec_type,codec_name,width,height,r_frame_rate,pix_fmt,sample_rate",
                          "-of", "json", str(p)], capture_output=True, text=True, encoding="utf-8", errors="replace",
                         timeout=60, check=False)
    try:
        d = json.loads(out.stdout or "{}")
        dur = float(d["format"]["duration"])
    except (KeyError, ValueError, TypeError) as exc:
        raise VideoLabError(f"cannot read {p.name}") from exc
    vs = [s for s in d.get("streams", []) if s.get("codec_type") == "video" and s.get("codec_name") not in ("mjpeg", "png")]
    if not vs:
        raise VideoLabError(f"{p.name} has no video stream")
    v = vs[0]
    num, _, den = str(v.get("r_frame_rate", "25/1")).partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 25.0
    aud = next((s for s in d.get("streams", []) if s.get("codec_type") == "audio"), None)
    return VideoInfo(int(v["width"]), int(v["height"]), round(fps, 3), dur, aud is not None, str(v.get("codec_name")),
                     aud.get("codec_name") if aud else None, str(v.get("pix_fmt", "")),
                     int(aud["sample_rate"]) if aud and str(aud.get("sample_rate", "")).isdigit() else None)


def out_name(src: Path | str, out_dir: Path | str | None, label: str, ext: str | None = None) -> Path:
    from navig_audio.mastering.master import unique_path

    s = Path(src)
    d = Path(out_dir) if out_dir else s.parent
    d.mkdir(parents=True, exist_ok=True)
    return unique_path(d / f"{s.stem}.{label}{ext or s.suffix}")


def frames(path: Path | str, *, width: int, height: int, fps: float | None = None, start: float = 0.0,
           duration: float | None = None, gray: bool = False) -> Iterator[np.ndarray]:
    """Decode frames as ``(height, width, 3)`` uint8 (or ``(h, w)`` when ``gray``)."""
    args = [_exe("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error"]
    if start:
        args += ["-ss", f"{start:.3f}"]
    args += ["-i", str(path)]
    if duration:
        args += ["-t", f"{duration:.3f}"]
    vf = f"scale={width}:{height}" + (f",fps={fps}" if fps else "")
    pix = "gray" if gray else "rgb24"
    args += ["-vf", vf, "-f", "rawvideo", "-pix_fmt", pix, "-"]
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)  # noqa: S603
    size = width * height * (1 if gray else 3)
    try:
        while True:
            buf = proc.stdout.read(size)
            if len(buf) < size:
                break
            arr = np.frombuffer(buf, np.uint8)
            yield arr.reshape(height, width) if gray else arr.reshape(height, width, 3)
    finally:
        proc.stdout.close()
        proc.kill()
        proc.wait()


def motion_profile(path: Path | str, *, fps: float = 4.0) -> tuple[np.ndarray, np.ndarray]:
    """(times, mean absolute frame difference 0..1) on a 160x90 greyscale proxy."""
    prev, vals, t = None, [], []
    for i, f in enumerate(frames(path, width=160, height=90, fps=fps, gray=True)):
        g = f.astype(np.float32) / 255.0
        vals.append(0.0 if prev is None else float(np.mean(np.abs(g - prev))))
        t.append(i / fps)
        prev = g
    return np.array(t), np.array(vals)


def audio_energy(path: Path | str, *, hop_s: float = 0.25) -> tuple[np.ndarray, np.ndarray]:
    """(times, RMS dB) of the sound track — empty arrays when there is none."""
    exe = _exe("ffmpeg")
    proc = subprocess.run([exe, "-hide_banner", "-nostdin", "-v", "error", "-i", str(path), "-vn", "-ac", "1",  # noqa: S603
                           "-ar", "8000", "-f", "f32le", "-"], capture_output=True, timeout=600, check=False)
    x = np.frombuffer(proc.stdout, "<f4")
    if x.size < 800:
        return np.zeros(0), np.zeros(0)
    n = int(8000 * hop_s)
    k = x.size // n
    rms = np.sqrt((x[: k * n].reshape(k, n).astype(np.float64) ** 2).mean(1))
    return np.arange(k) * hop_s, 20 * np.log10(rms + 1e-9)
