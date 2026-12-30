"""Re-encode videos to HEVC when that makes them smaller — and prove the copy before using it.

A copy counts only when it is HEVC, keeps every picture, sound and subtitle stream, matches the
source's duration, decodes from start to end and is smaller. Without ``replace`` the original is
left alone and the copy is written beside it as ``<name>.hevc.<ext>``. With ``replace`` the
original is moved into a trash folder (never deleted) and the copy takes its name.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

VIDEO_EXT = (".mp4", ".mov", ".m4v", ".mkv")
ENCODERS = ("auto", "nvenc", "x265")
_SKIP_DIRS = frozenset({".trash", "_trash", ".mediaexplorer", "$recycle.bin"})
_TMP = ".shrink-tmp"
DURATION_TOLERANCE_S = 1.5


class ShrinkError(RuntimeError):
    """The request cannot be carried out (no ffmpeg, unknown encoder)."""


@dataclass
class Item:
    path: str
    status: str  # would-encode | shrunk | replaced | skipped | no-gain | failed
    detail: str = ""
    before: int = 0
    after: int = 0
    output: str = ""


def _tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise ShrinkError(f"{name} not found on PATH (winget install ffmpeg)")
    return found


def _run(command: list[str], timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, check=False)


def probe(path: Path) -> dict | None:
    """``{streams: {type: count}, codec, duration, mbps}`` or None when unreadable."""
    done = _run([_tool("ffprobe"), "-v", "error", "-show_entries",
                 "stream=codec_type,codec_name:stream_disposition=attached_pic:format=duration,bit_rate",
                 "-of", "json", str(path)], 120)
    try:
        data = json.loads(done.stdout)
        streams = data["streams"]
        duration = float(data["format"]["duration"])
    except (ValueError, KeyError, TypeError):
        return None
    counts: dict[str, int] = {}
    codec = ""
    for stream in streams:
        kind = stream.get("codec_type", "data")
        if stream.get("disposition", {}).get("attached_pic"):
            kind = "cover"
        elif kind == "video" and not codec:
            codec = stream.get("codec_name", "")
        counts[kind] = counts.get(kind, 0) + 1
    if done.returncode != 0 or not codec:
        return None
    bit_rate = data["format"].get("bit_rate")
    return {"streams": counts, "codec": codec, "duration": duration,
            "mbps": float(bit_rate) / 1e6 if str(bit_rate).isdigit() else None}


def would_drop(info: dict) -> int:
    """Streams a re-encode leaves behind: data tracks, attachments, covers, extra pictures."""
    counts = info["streams"]
    return (max(0, counts.get("video", 0) - 1)
            + sum(n for kind, n in counts.items() if kind not in ("video", "audio", "subtitle")))


def pick_encoder(choice: str) -> str:
    if choice not in ENCODERS:
        raise ShrinkError(f"--encoder is one of {', '.join(ENCODERS)}")
    if choice == "x265":
        return "libx265"
    trial = _run([_tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "color=s=320x240:d=0.2",
                  "-c:v", "hevc_nvenc", "-f", "null", "-"], 60)
    if trial.returncode == 0:
        return "hevc_nvenc"
    if choice == "nvenc":
        raise ShrinkError("this machine cannot encode with NVENC")
    return "libx265"


def encode_command(source: Path, target: Path, *, encoder: str, quality: int, preset: str | None) -> list[str]:
    command = [_tool("ffmpeg"), "-v", "error", "-nostdin", "-y", "-i", str(source),
               "-map", "0:V:0", "-map", "0:a?", "-map", "0:s?", "-c:a", "copy", "-c:s", "copy"]
    if encoder == "hevc_nvenc":
        command += ["-c:v", encoder, "-preset", preset or "p7", "-tune", "hq", "-rc", "vbr",
                    "-cq", str(quality), "-b:v", "0"]
    else:
        command += ["-c:v", "libx265", "-preset", preset or "medium", "-crf", str(quality),
                    "-x265-params", "log-level=error"]
    command += ["-map_metadata", "0"]
    if source.suffix.lower() != ".mkv":
        # use_metadata_tags keeps phone tags such as the recording location
        command += ["-tag:v", "hvc1", "-movflags", "+faststart+use_metadata_tags"]
    return [*command, str(target)]


def verify(source_info: dict, copy: Path) -> str:
    """Empty when *copy* is a faithful HEVC version of the source, else what is wrong."""
    info = probe(copy)
    if info is None:
        return "copy cannot be read"
    if info["codec"] != "hevc":
        return f"copy is {info['codec']}, not hevc"
    for kind in ("video", "audio", "subtitle"):
        want = 1 if kind == "video" else source_info["streams"].get(kind, 0)
        if info["streams"].get(kind, 0) != want:
            return f"{kind} streams differ ({info['streams'].get(kind, 0)} instead of {want})"
    if abs(info["duration"] - source_info["duration"]) > DURATION_TOLERANCE_S:
        return f"duration differs ({info['duration']:.1f}s instead of {source_info['duration']:.1f}s)"
    done = _run([_tool("ffmpeg"), "-v", "error", "-xerror", "-nostdin", "-i", str(copy), "-map", "0",
                 "-f", "null", "-"])
    if done.returncode != 0 or done.stderr.strip():
        return f"copy does not decode: {done.stderr.strip()[:150]}"
    return ""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def move_verified(source: Path, target: Path) -> None:
    """Move without ever having fewer than one good copy; refuses to overwrite."""
    if target.exists():
        raise FileExistsError(errno.EEXIST, "already exists", str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(source, target)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    shutil.copy2(source, target)
    if _sha256(source) != _sha256(target):
        target.unlink()
        raise OSError(f"copy to {target} did not match; original kept")
    source.unlink()


def _free(path: Path) -> Path:
    candidate, n = path, 2
    while candidate.exists():
        candidate = path.with_name(f"{path.stem}-{n}{path.suffix}")
        n += 1
    return candidate


def videos(root: Path) -> list[Path]:
    if root.is_file():
        return [root]
    found = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d.lower() not in _SKIP_DIRS)
        found += [Path(folder, name) for name in sorted(files)
                  if Path(name).suffix.lower() in VIDEO_EXT and _TMP not in name]
    return found


def shrink(root: Path, *, apply: bool = False, replace: bool = False, out_dir: Path | None = None,
           trash: Path | None = None, quality: int = 26, encoder: str = "auto", preset: str | None = None,
           min_mb: float = 20.0, min_mbps: float = 3.0, allow_drop: bool = False, limit: int = 0,
           progress=None) -> list[Item]:
    """Plan (default) or perform the re-encode of one video or every video under *root*."""
    root = Path(root)
    base = root if root.is_dir() else root.parent
    trash = Path(trash) if trash else base / ".trash" / "video-shrink"
    state = base / ".mediaexplorer" / "shrink-no-gain.json"
    try:
        no_gain = set(json.loads(state.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        no_gain = set()
    chosen = pick_encoder(encoder) if apply else ""
    items: list[Item] = []
    encoded = 0
    for path in videos(root):
        size = path.stat().st_size
        key = f"{path.relative_to(base).as_posix()}|{size}|{path.stat().st_mtime_ns}|{quality}"

        def add(status: str, detail: str = "", **extra) -> None:
            items.append(Item(str(path), status, detail, size, **extra))

        relative = path.relative_to(base)
        beside = f"{path.stem}.hevc{path.suffix}"
        target = (Path(out_dir) / relative.with_name(beside)) if out_dir else path.with_name(beside)
        if not replace and target.exists():
            add("skipped", "already shrunk", output=str(target))
            continue
        if size < min_mb * 1024 * 1024:
            add("skipped", "small")
            continue
        info = probe(path)
        if info is None:
            add("skipped", "cannot be read as video")
        elif info["codec"] in ("hevc", "av1"):
            add("skipped", f"already {info['codec']}")
        elif info["mbps"] is not None and info["mbps"] < min_mbps:
            add("skipped", f"low bitrate ({info['mbps']:.1f} Mbps)")
        elif key in no_gain:
            add("skipped", "did not get smaller last time")
        elif replace and would_drop(info) and not allow_drop:
            add("skipped", f"has {would_drop(info)} data/cover stream(s) a re-encode would lose")
        elif limit and encoded >= limit:
            break
        elif not apply:
            encoded += 1
            add("would-encode", f"{info['codec']} {info['mbps'] or 0:.1f} Mbps")
        else:
            encoded += 1
            if progress:
                progress(path)
            item = _encode_one(path, info, target, base, trash, replace=replace, encoder=chosen,
                               quality=quality, preset=preset)
            items.append(item)
            if item.status == "no-gain":
                no_gain.add(key)
                state.parent.mkdir(parents=True, exist_ok=True)
                state.write_text(json.dumps(sorted(no_gain)), encoding="utf-8")
    return items


def _encode_one(path: Path, info: dict, target: Path, base: Path, trash: Path, *, replace: bool,
                encoder: str, quality: int, preset: str | None) -> Item:
    before = path.stat().st_size
    workdir = path.parent if replace else target.parent
    workdir.mkdir(parents=True, exist_ok=True)
    temp = workdir / f"{path.stem}{_TMP}{path.suffix}"

    def failed(detail: str) -> Item:
        return Item(str(path), "failed", detail, before)

    try:
        done = _run(encode_command(path, temp, encoder=encoder, quality=quality, preset=preset))
        if done.returncode != 0 or not temp.is_file():
            return failed(f"encode failed: {done.stderr.strip()[-200:]}")
        problem = verify(info, temp)
        if problem:
            return failed(problem)
        after = temp.stat().st_size
        if after >= before:
            return Item(str(path), "no-gain", "the copy was not smaller", before, after)
        shutil.copystat(path, temp)
        if not replace:
            os.replace(temp, target)
            return Item(str(path), "shrunk", "original kept", before, after, str(target))
        parked = _free(trash / path.relative_to(base))
        move_verified(path, parked)
        try:
            os.replace(temp, path)
        except OSError as exc:
            move_verified(parked, path)
            return failed(f"could not put the copy in place, original restored: {exc}")
        item = Item(str(path), "replaced", f"original in {parked}", before, after, str(path))
        with (trash / "manifest.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "original": str(parked),
                                 **asdict(item)}, ensure_ascii=False) + "\n")
        return item
    except OSError as exc:
        return failed(str(exc)[:200])
    finally:
        temp.unlink(missing_ok=True)


# ── single-file helpers ────────────────────────────────────────────────────────

_TRANSCODE = {"mp4": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart"],
              "mov": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"],
              "mkv": ["-c:v", "libx264", "-c:a", "aac"],
              "webm": ["-c:v", "libvpx-vp9", "-b:v", "0", "-c:a", "libopus"]}


def transcode(source: Path, to: str, *, crf: int | None = None, out_dir: Path | None = None) -> Path:
    """A new file in another container; the source is only read, nothing is overwritten."""
    to = to.lower().lstrip(".")
    if to not in _TRANSCODE:
        raise ShrinkError(f"--to is one of {', '.join(_TRANSCODE)}")
    folder = Path(out_dir) if out_dir else source.parent
    folder.mkdir(parents=True, exist_ok=True)
    target = _free(folder / f"{source.stem}.{to}")
    quality = crf if crf is not None else (32 if to == "webm" else 21)
    done = _run([_tool("ffmpeg"), "-v", "error", "-nostdin", "-n", "-i", str(source), "-map", "0:V:0?",
                 "-map", "0:a?", *_TRANSCODE[to], "-crf", str(quality), "-map_metadata", "0", str(target)])
    if done.returncode != 0:
        target.unlink(missing_ok=True)
        raise ShrinkError(f"conversion failed: {done.stderr.strip()[-200:]}")
    return target


def thumbnail(source: Path, *, at: float = 5.0, output: Path | None = None) -> Path:
    """One frame as a JPEG. A time past the end takes the middle frame instead."""
    info = probe(source)
    if info is None:
        raise ShrinkError(f"cannot be read as video: {source.name}")
    if at >= info["duration"]:
        at = info["duration"] / 2
    target = Path(output) if output else _free(source.with_suffix(".jpg"))
    if target.exists():
        raise ShrinkError(f"already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    done = _run([_tool("ffmpeg"), "-v", "error", "-nostdin", "-n", "-ss", f"{at:.3f}", "-i", str(source),
                 "-frames:v", "1", "-q:v", "2", str(target)], 300)
    if done.returncode != 0 or not target.is_file():
        raise ShrinkError(f"no frame written: {done.stderr.strip()[-200:]}")
    return target
