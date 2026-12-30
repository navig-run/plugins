"""Local audio downloads — the app has no "save a file" API, so NAVIG owns this pipeline.

The app can *stream* music; it cannot hand a file to the operator. The best way to get a
tagged, verified local copy is the tool NAVIG already ships for downloads (``yt-dlp``) plus
FFmpeg, which is what the browser downloader and the media plugins already rely on:

    resolve (app) ─▶ yt-dlp bestaudio ─▶ FFmpeg extract + tags + cover ─▶ ffprobe verify
                  ─▶ file + sha256 + provenance sidecar (+ NAVIG refs when asked)

Two hard rules, both enforced in code and pinned by tests:

* **Never launder media.** A downloaded file is provenance-stamped ``ytm-download`` in a
  sidecar; :mod:`navig_youtube_music.upload` refuses to upload anything carrying that stamp.
  Downloads are personal offline copies — no DRM, no redistribution.
* **A returned path is verified**, not assumed: the file must exist, be non-empty, and its
  ffprobe duration must be within a small tolerance of the track's duration when the app
  knows it.

Measured on the operator's machine (2026-10-21): the default yt-dlp client returned HTTP 403
for the media stream while ``player_client=android`` downloaded it; so the client list is
explicit and ordered, and a failure says which clients were tried. yt-dlp goes stale; the
error hint tells the operator how to update it instead of silently retrying forever.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import state as statemod
from .errors import (
    DOWNLOAD_FAILED,
    DOWNLOAD_WRITE_FAILED,
    ENGINE_MISSING,
    FFMPEG_MISSING,
    FILE_NOT_FOUND,
    FILE_UNSUPPORTED,
    INVALID_INPUT,
    MusicError,
)

#: Audio containers the pipeline can produce (yt-dlp postprocessor codec names).
FORMATS: dict[str, str] = {"mp3": "mp3", "m4a": "m4a", "opus": "opus", "flac": "flac"}

#: Ordered yt-dlp player clients. The default client is missing on purpose: it 403s against
#: current YouTube media (measured), and yt-dlp tries this list in order.
PLAYER_CLIENTS = ("android", "android_vr", "ios", "tv", "web")

class _SilentLogger:
    """yt-dlp prints provider errors itself; the CLI renders the typed error instead."""

    def debug(self, message):  # noqa: ANN001, ARG002
        return None

    def warning(self, message):  # noqa: ANN001, ARG002
        return None

    def error(self, message):  # noqa: ANN001, ARG002
        return None

#: Sidecar suffix that marks a NAVIG download (and blocks upload as non-owned).
SIDECAR_SUFFIX = ".navig.json"

DEFAULT_QUALITY = "320"
DURATION_TOLERANCE_S = 2.5


@dataclass(frozen=True)
class Engine:
    yt_dlp_version: str
    ffmpeg: str
    ffprobe: str

    @property
    def available(self) -> bool:
        return bool(self.yt_dlp_version and self.ffmpeg and self.ffprobe)

    def as_dict(self) -> dict[str, Any]:
        return {
            "yt_dlp_version": self.yt_dlp_version,
            "ffmpeg": self.ffmpeg,
            "ffprobe": self.ffprobe,
            "available": self.available,
        }


def engine() -> Engine:
    """Report the download engine without importing yt-dlp unless it is installed."""
    try:
        import yt_dlp  # noqa: PLC0415 - optional at module import time

        version = str(getattr(yt_dlp.version, "__version__", "") or "")
    except ImportError:
        version = ""
    return Engine(
        yt_dlp_version=version,
        ffmpeg=shutil.which("ffmpeg") or "",
        ffprobe=shutil.which("ffprobe") or "",
    )


def _require_engine() -> Engine:
    info = engine()
    if not info.yt_dlp_version:
        raise MusicError(
            ENGINE_MISSING,
            "the yt-dlp download engine is not installed",
            "Install it with: pip install 'yt-dlp>=2025' (or `navig download` already needs it).",
            {"engine": info.as_dict()},
        )
    if not info.ffmpeg or not info.ffprobe:
        raise MusicError(
            FFMPEG_MISSING,
            "FFmpeg/ffprobe are required to tag and verify downloaded audio",
            "Install FFmpeg and make sure `ffmpeg` and `ffprobe` are on PATH.",
            {"engine": info.as_dict()},
        )
    return info


# ── probing / naming ──────────────────────────────────────────────────────────


def probe_audio(path: str | Path) -> dict[str, Any]:
    """ffprobe a local audio file: format, codec, duration, tags, cover-art presence."""
    target = Path(path)
    if not target.is_file():
        raise MusicError(FILE_NOT_FOUND, f"no such file: {target}", "Pass an existing path.")
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise MusicError(FFMPEG_MISSING, "ffprobe is required to inspect audio files")
    completed = subprocess.run(
        [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams",
         str(target)],
        capture_output=True,
        timeout=60,
        check=False,
    )
    if completed.returncode != 0:
        raise MusicError(
            FILE_UNSUPPORTED,
            f"ffprobe cannot read {target.name}",
            "The file may be corrupt or not audio. Try another file.",
            {"stderr": completed.stderr.decode("utf-8", "replace")[:400]},
        )
    try:
        payload = json.loads(completed.stdout.decode("utf-8", "replace"))
    except ValueError as exc:
        raise MusicError(FILE_UNSUPPORTED, f"ffprobe returned unparseable output: {exc}") from exc
    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}
    tags = {str(k).lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}
    audio = next((row for row in streams if row.get("codec_type") == "audio"), {})
    if not audio:
        raise MusicError(FILE_UNSUPPORTED, f"{target.name} has no audio stream")
    return {
        "path": str(target),
        "bytes": target.stat().st_size,
        "sha256": sha256_file(target),
        "format_name": fmt.get("format_name", ""),
        "duration_seconds": _float(fmt.get("duration")),
        "codec": audio.get("codec_name", ""),
        "sample_rate": _int(audio.get("sample_rate")),
        "channels": _int(audio.get("channels")),
        "tags": {key: tags[key] for key in ("title", "artist", "album", "date") if key in tags},
        "has_cover": any(row.get("codec_type") == "video" for row in streams),
        "provenance": "ffprobe",
    }


def _float(value: Any) -> float:
    try:
        return round(float(value), 3)
    except (TypeError, ValueError):
        return 0.0


def _int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_name(text: str, *, limit: int = 120) -> str:
    """A filename that survives Windows (no ``<>:"/\\|?*``, no trailing dot/space)."""
    folded = unicodedata.normalize("NFKC", text or "")
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", folded)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return (cleaned or "track")[:limit]


def downloads_dir() -> Path:
    return statemod.data_root() / "downloads"


def sidecar_path(path: str | Path) -> Path:
    return Path(f"{path}{SIDECAR_SUFFIX}")


def read_sidecar(path: str | Path) -> dict[str, Any]:
    try:
        data = json.loads(sidecar_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def is_navig_download(path: str | Path) -> bool:
    return bool(read_sidecar(path))


def _write_sidecar(path: Path, payload: dict[str, Any]) -> Path:
    sidecar = sidecar_path(path)
    temp = sidecar.with_suffix(sidecar.suffix + ".tmp")
    try:
        temp.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        os.replace(temp, sidecar)
    except OSError as exc:
        raise MusicError(
            DOWNLOAD_WRITE_FAILED, f"could not write the provenance sidecar next to {path.name}: {exc}"
        ) from exc
    return sidecar


# ── the download itself ───────────────────────────────────────────────────────


def _yt_dlp_options(
    *, fmt: str, quality: str, work_dir: Path, cover: bool, client: str
) -> dict[str, Any]:
    codec = FORMATS[fmt]
    postprocessors: list[dict[str, Any]] = [
        {"key": "FFmpegExtractAudio", "preferredcodec": codec, "preferredquality": quality},
        {"key": "FFmpegMetadata"},
    ]
    if cover:
        postprocessors.append({"key": "EmbedThumbnail"})
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "format": "bestaudio/best",
        "outtmpl": str(work_dir / "%(id)s.%(ext)s"),
        "writethumbnail": bool(cover),
        "postprocessors": postprocessors,
        "extractor_args": {"youtube": {"player_client": [client]}},
        "logger": _SilentLogger(),
        "retries": 3,
        "fragment_retries": 2,
        "socket_timeout": 20,
        "consoletitle": False,
    }


def download_track(
    *,
    video_id: str = "",
    url: str = "",
    title_hint: str = "",
    artists_hint: str = "",
    album_hint: str = "",
    duration_hint: float = 0.0,
    fmt: str = "mp3",
    quality: str = DEFAULT_QUALITY,
    out_dir: str | Path | None = None,
    cover: bool = True,
) -> dict[str, Any]:
    """Download one audio track and return a verified record.

    ``video_id`` or ``url`` is required. ``*_hint`` values come from the app and are only
    used for the filename/manifest — the download's own metadata wins when present.
    """
    fmt = (fmt or "mp3").strip().lower()
    if fmt not in FORMATS:
        raise MusicError(
            INVALID_INPUT,
            f"unsupported audio format {fmt!r}",
            f"Choose one of: {', '.join(sorted(FORMATS))}",
        )
    video_id = (video_id or "").strip()
    source_url = (url or "").strip() or (
        f"https://music.youtube.com/watch?v={video_id}" if video_id else ""
    )
    if not source_url:
        raise MusicError(INVALID_INPUT, "download needs a video id or a URL")
    _require_engine()
    target_dir = Path(out_dir).expanduser() if out_dir else downloads_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    work_root = target_dir / f".navig-{os.getpid()}-{int(time.time() * 1000)}"
    work_root.mkdir(parents=True, exist_ok=False)

    import yt_dlp  # noqa: PLC0415 - only after _require_engine()

    started = time.monotonic()
    info: dict[str, Any] = {}
    error_text = ""
    tried: list[str] = []
    # Whole-attempt client rotation: yt-dlp's own preference list can extract with one client
    # and then 403 on another's media URL (measured 2026-10-21), so each client gets its own
    # attempt and the first success wins.
    for client in PLAYER_CLIENTS:
        tried.append(client)
        attempt_dir = work_root / client
        attempt_dir.mkdir(parents=True, exist_ok=True)
        try:
            with yt_dlp.YoutubeDL(
                _yt_dlp_options(
                    fmt=fmt, quality=quality, work_dir=attempt_dir, cover=cover, client=client
                )
            ) as ydl:
                info = ydl.extract_info(source_url, download=True) or {}
            work_dir = attempt_dir
            error_text = ""
            break
        except Exception as exc:  # noqa: BLE001 - every yt-dlp failure becomes a typed error
            error_text = f"{client}: {type(exc).__name__}: {str(exc).splitlines()[-1][:200]}"
    if error_text:
        hint = (
            "The page refused the media request. yt-dlp goes stale quickly: update it "
            f"(`pip install -U yt-dlp`) and retry. Clients tried: {', '.join(tried)}."
            if "403" in error_text or "unable to download" in error_text.lower()
            else "Check the URL still plays in the app, then retry with --video-id."
        )
        shutil.rmtree(work_root, ignore_errors=True)
        raise MusicError(
            DOWNLOAD_FAILED,
            f"could not download {title_hint or video_id or source_url}: {error_text[:240]}",
            hint,
            {"url": source_url, "video_id": video_id, "clients": tried},
        )

    produced = sorted(
        (p for p in work_dir.iterdir() if p.is_file() and not p.name.endswith(".json")),
        key=lambda item: item.stat().st_size,
        reverse=True,
    )
    audio = next((p for p in produced if p.suffix.lower() == f".{FORMATS[fmt]}"), None)
    if audio is None:
        shutil.rmtree(work_root, ignore_errors=True)
        raise MusicError(
            DOWNLOAD_FAILED,
            "the download finished but produced no audio file",
            "This usually means a missing FFmpeg postprocessor; run `navig music capabilities`.",
            {"url": source_url, "produced": [p.name for p in produced]},
        )

    final_title = str(info.get("track") or info.get("title") or title_hint or video_id)
    final_artist = str(
        info.get("artist") or info.get("creator") or info.get("uploader") or artists_hint
    )
    final_album = str(info.get("album") or album_hint or "")
    stem = safe_name(
        f"{final_artist} - {final_title}" if final_artist else final_title, limit=110
    )
    final_path = _unique_path(target_dir / f"{stem}.{FORMATS[fmt]}")
    try:
        os.replace(audio, final_path)
    except OSError as exc:
        shutil.rmtree(work_root, ignore_errors=True)
        raise MusicError(
            DOWNLOAD_WRITE_FAILED, f"could not move the downloaded file into place: {exc}"
        ) from exc
    _cleanup_workdir(work_root)

    inspection = probe_audio(final_path)
    expected_duration = _float(info.get("duration")) or _float(duration_hint)
    warnings: list[str] = []
    verified = True
    if expected_duration:
        drift = abs(inspection["duration_seconds"] - expected_duration)
        if drift > DURATION_TOLERANCE_S:
            verified = False
            warnings.append(
                f"duration differs from the app's {expected_duration:.1f}s by {drift:.1f}s"
            )
    if inspection["bytes"] <= 0:
        verified = False
        warnings.append("the downloaded file is empty")

    record = {
        "track": {
            "id": video_id or str(info.get("id") or ""),
            "title": final_title,
            "artists": [final_artist] if final_artist else [],
            "album": final_album,
            "duration_seconds": round(expected_duration) if expected_duration else None,
        },
        "file": str(final_path),
        "format": fmt,
        "codec": inspection["codec"],
        "bytes": inspection["bytes"],
        "sha256": inspection["sha256"],
        "duration_seconds": inspection["duration_seconds"],
        "has_cover": inspection["has_cover"],
        "tags": inspection["tags"],
        "source_url": source_url,
        "provenance": {"kind": "ytm-download", "video_id": video_id, "engine": "yt-dlp"},
        "verified": verified,
        "warnings": warnings,
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "sidecar": "",
    }
    sidecar = _write_sidecar(
        final_path,
        {
            "schema_version": "1.0",
            "kind": "navig-youtube-music-download",
            "downloaded_at": _utc_now(),
            "source": {
                "kind": "ytm-download",
                "url": source_url,
                "video_id": video_id or str(info.get("id") or ""),
                "title": final_title,
                "artists": [final_artist] if final_artist else [],
            },
            "file": {"name": final_path.name, "bytes": inspection["bytes"],
                     "sha256": inspection["sha256"]},
        },
    )
    record["sidecar"] = str(sidecar)
    return record


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for index in range(2, 1000):
        candidate = path.with_name(f"{stem} ({index}){suffix}")
        if not candidate.exists():
            return candidate
    raise MusicError(
        DOWNLOAD_WRITE_FAILED,
        f"too many files named like {path.name} in {path.parent}",
        "Download into a new --out directory.",
    )


def _cleanup_workdir(work_dir: Path) -> None:
    shutil.rmtree(work_dir, ignore_errors=True)


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def write_manifest(path: str | Path, records: list[dict[str, Any]]) -> Path:
    """Write/merge a JSON manifest of downloads next to the files (checksums included)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    existing: list[dict[str, Any]] = []
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing = [row for row in loaded if isinstance(row, dict)]
        except (OSError, ValueError):
            existing = []
    by_sha = {row.get("sha256"): row for row in existing if row.get("sha256")}
    for record in records:
        by_sha[record.get("sha256")] = record
    merged = sorted(by_sha.values(), key=lambda row: str(row.get("file", "")))
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, target)
    return target
