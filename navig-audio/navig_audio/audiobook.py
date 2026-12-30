"""Join the parts of a book (or any split recording) into one file without re-encoding.

The parts are only read and stay where they are. The result is kept when its duration matches
the sum of the parts.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

PART_EXT = frozenset({".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".opus", ".flac", ".wav"})


class MergeError(RuntimeError):
    """These parts cannot be joined losslessly; the message says why."""


def natural_key(path: Path) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", path.name)]


def parts_of(folder: Path) -> list[Path]:
    return sorted((p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in PART_EXT), key=natural_key)


def _probe(path: Path) -> tuple[tuple, float]:
    done = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=codec_name,sample_rate,channels:format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False)
    try:
        data = json.loads(done.stdout)
        stream = data["streams"][0]
        return ((stream["codec_name"], stream["sample_rate"], stream["channels"]),
                float(data["format"]["duration"]))
    except (ValueError, KeyError, IndexError, TypeError):
        raise MergeError(f"cannot read {path.name}") from None


def plan(folder: Path, out_dir: Path | None = None) -> dict:
    """``{parts, output, seconds}`` for one folder; raises :class:`MergeError` when unsafe."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise MergeError("ffmpeg not found on PATH (winget install ffmpeg)")
    parts = parts_of(folder)
    if len(parts) < 2:
        raise MergeError(f"{len(parts)} audio file(s): nothing to join")
    if len({p.suffix.lower() for p in parts}) > 1:
        raise MergeError("mixed file types: " + ", ".join(sorted({p.suffix.lower() for p in parts})))
    if empty := [p.name for p in parts if p.stat().st_size == 0]:
        raise MergeError(f"empty part(s): {', '.join(empty[:3])}")
    probes = [_probe(p) for p in parts]
    if len({fmt for fmt, _ in probes}) > 1:
        raise MergeError("parts differ in codec, sample rate or channels")
    output = Path(out_dir or folder.parent) / f"{folder.name}{parts[0].suffix.lower()}"
    return {"parts": parts, "output": output, "seconds": sum(d for _, d in probes)}


def merge(folder: Path, out_dir: Path | None = None) -> Path:
    """Write the joined file. Never overwrites."""
    job = plan(folder, out_dir)
    output: Path = job["output"]
    if output.exists():
        raise MergeError(f"already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="navig-merge-") as work:
        listing = Path(work) / "parts.txt"
        quoted = (str(p.resolve()).replace("'", "'\\''") for p in job["parts"])
        listing.write_text("".join(f"file '{p}'\n" for p in quoted), encoding="utf-8")
        temp = output.with_name(f"{output.stem}.merging{output.suffix}")
        try:
            done = subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
                 "-map", "0:a", "-c", "copy", "-map_metadata", "0", str(temp)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
            if done.returncode != 0:
                raise MergeError(f"joining failed: {done.stderr.strip()[-200:]}")
            got = _probe(temp)[1]
            if abs(got - job["seconds"]) > max(2.0, 0.1 * len(job["parts"])):
                raise MergeError(f"result is {got:.0f}s but the parts add up to {job['seconds']:.0f}s")
            temp.rename(output)
        finally:
            temp.unlink(missing_ok=True)
    return output
