"""Archive a closed recording session, and plan its clips from its markers.

``archive()`` copies one session (``session.json`` + ``markers.jsonl`` + the
recording) to ``<dest>/<sessionId>/`` and VERIFIES the copy (size + sha256 of
both sides) before it records anything — a copy that does not match is
deleted and reported, never trusted. Re-running is a no-op once verified.
Nothing local is ever deleted: freeing the PC is the operator's own move.

``build_edl()`` turns the markers into plan-21 EDL v1 (the timeline
``navig video cut`` renders): one output per marker, a window of ``pre``
seconds before to ``post`` seconds after its ``tOffset``, clamped to the
recording. Marker kinds can be filtered (e.g. only ``cue`` and ``bookmark``).
The EDL lives beside the archived recording, so cutting reads the archive copy
and editing the EDL then re-running ``navig video cut`` IS the edit loop.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_CHUNK = 8 * 1024 * 1024


class ArchiveError(RuntimeError):
    """The session cannot be archived as asked (usage-level, not an I/O fluke)."""


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def read_markers(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            m = json.loads(line)
        except ValueError:
            continue  # one bad line never loses the rest
        if isinstance(m, dict) and isinstance(m.get("tOffset"), (int, float)):
            out.append(m)
    return out


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "marker"


def build_edl(
    session: dict[str, Any],
    markers: list[dict[str, Any]],
    *,
    recording_name: str,
    pre: float = 8.0,
    post: float = 20.0,
    kinds: set[str] | None = None,
    media_duration: float | None = None,
) -> dict[str, Any]:
    """*media_duration* is the recording's measured length in seconds. Marker
    offsets are OBS's own output clock, so that is what clips clamp to; the
    session's wall-clock interval is only the fallback when it is unknown."""
    if pre < 0 or post <= 0:
        raise ArchiveError("--pre must be ≥ 0 and --post > 0")
    duration: float | None = media_duration if media_duration and media_duration > 0 else None
    if duration is None and session.get("endEpoch") and session.get("startEpoch"):
        duration = (float(session["endEpoch"]) - float(session["startEpoch"])) / 1000.0
    outputs: list[dict[str, Any]] = []
    for i, m in enumerate(markers, 1):
        kind = str(m.get("kind") or "bookmark")
        if kinds and kind not in kinds:
            continue
        t = float(m["tOffset"])
        t0 = max(0.0, t - pre)
        t1 = t + post if duration is None else min(duration, t + post)
        if t1 <= t0:
            continue  # a marker at the very end leaves no window
        name = f"{i:02d}-{kind}-{_slug(str(m.get('label') or kind))}"
        outputs.append({
            "id": name,
            "file": f"clips/{name}.mp4",
            "segments": [{"src": "rec", "t0": round(t0, 3), "t1": round(t1, 3)}],
            "note": str(m.get("label") or ""),
        })
    return {
        "edlVersion": 1,
        "session": session.get("sessionId"),
        "sources": [{"id": "rec", "path": recording_name}],
        "outputs": outputs,
    }


def _already_copied(src: Path, dst: Path) -> bool:
    """True when ``dst`` is already a hash-identical copy (a rerun writes no recording bytes)."""
    return dst.is_file() and dst.stat().st_size == src.stat().st_size and sha256(dst) == sha256(src)


def _copy_verified(src: Path, dst: Path) -> str:
    """Copy via ``.part`` + rename; return the verified sha256 (raise on mismatch)."""
    want = sha256(src)
    if dst.is_file() and dst.stat().st_size == src.stat().st_size and sha256(dst) == want:
        return want
    part = dst.with_name(dst.name + ".part")
    shutil.copyfile(src, part)
    got = sha256(part)
    if got != want or part.stat().st_size != src.stat().st_size:
        part.unlink(missing_ok=True)
        raise OSError(f"copy of {src.name} does not match the original (sha256 differs) — not kept")
    part.replace(dst)
    return want


def probe_seconds(path: Path) -> float | None:
    """The recording's real length (ffprobe), or None when it cannot be measured."""
    from navig_obs.show.say import probe_ms

    ms = probe_ms(path)
    return ms / 1000.0 if ms else None


def archive(
    session_dir: Path,
    dest_root: Path,
    *,
    pre: float = 8.0,
    post: float = 20.0,
    kinds: set[str] | None = None,
) -> dict[str, Any]:
    record_path = session_dir / "session.json"
    try:
        session = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ArchiveError(f"no readable session.json in {session_dir}") from exc
    if not session.get("endEpoch"):
        raise ArchiveError("session is still open — `navig obs session stop` first")
    rec = Path(str(session.get("recordingPath") or ""))
    if not session.get("recordingPath") or not rec.is_file():
        raise ArchiveError(f"recording file not found ({session.get('recordingPath') or 'none recorded'})")
    if not dest_root.exists():
        raise ArchiveError(f"archive destination does not exist: {dest_root} (create it, or check the share)")
    dest = dest_root / str(session.get("sessionId") or session_dir.name)
    free = shutil.disk_usage(dest_root).free
    if free < rec.stat().st_size * 1.05 and not _already_copied(rec, dest / rec.name):
        raise ArchiveError(f"not enough room at {dest_root}: {free / 1e9:.1f} GB free, "
                           f"recording is {rec.stat().st_size / 1e9:.1f} GB")
    dest.mkdir(parents=True, exist_ok=True)

    rec_sha = _copy_verified(rec, dest / rec.name)
    markers_name = session.get("markersFile", "markers.jsonl")
    markers_src = session_dir / markers_name
    if markers_src.is_file():
        _copy_verified(markers_src, dest / markers_name)
    markers = read_markers(markers_src)
    edl = build_edl(session, markers, recording_name=rec.name, pre=pre, post=post, kinds=kinds,
                    media_duration=probe_seconds(rec))
    (dest / "edl.json").write_text(json.dumps(edl, indent=1, ensure_ascii=False), encoding="utf-8")

    # session.json is contract 7 (frozen, additionalProperties: false) — it is
    # copied byte-for-byte, and the archive's own record is a sibling file.
    _copy_verified(record_path, dest / "session.json")
    stamp = {
        "sessionId": session.get("sessionId"),
        "dest": str(dest),
        "recording": rec.name,
        "recordingSha256": rec_sha,
        "bytes": rec.stat().st_size,
        "verifiedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "clips": len(edl["outputs"]),
    }
    for target in (dest / "archive.json", session_dir / "archive.json"):
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(stamp, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
    return {"dest": str(dest), "recording": rec.name, "sha256": rec_sha,
            "bytes": rec.stat().st_size, "markers": len(markers), "clips": len(edl["outputs"]),
            "edl": str(dest / "edl.json")}
