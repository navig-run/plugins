"""`navig obs session` + `navig obs marker` — one recording, one on-disk record.

A *session* is the durable record of one recording: `session.json` anchors the
recording clock (startEpoch + scene + collection + canvas), `markers.jsonl`
appends events with their `tOffset` (seconds into the recording). The shapes
are navig-obs's own public contract (README, "Integration contract"): frozen —
a consumer may rely on them, so they change only with a contract version.

Journey:

    navig obs record start
    navig obs session start --lang fr        # prints the session dir
    navig obs marker character-cue           # --session or NAVIG_OBS_SESSION
    navig obs record stop
    navig obs session stop                   # closes the record, finds the file
    navig obs session archive --clip         # verified copy to obs.archive_dir + clips

Sessions default under ``~/.navig/obs-sessions/<sessionId>/`` (media never
enters a repository); ``--dir`` / ``NAVIG_OBS_SESSIONS`` point elsewhere.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from navig_obs.commands._common import console, emit, fail, kv_table, notice, ok, request

session_app = typer.Typer(
    name="session",
    help="Recording sessions: session.json + markers.jsonl (the recording clock).",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)

KINDS = ("cue", "character", "scene", "mission", "anomaly", "bookmark", "incident")
VIDEO_SUFFIXES = (".mp4", ".mkv", ".mov", ".ts", ".flv", ".m4v")
CONTRACT_VERSION = 1


def _sessions_root(dir_opt: str | None) -> Path:
    base = dir_opt or os.environ.get("NAVIG_OBS_SESSIONS")
    if base:
        return Path(base).expanduser()
    return Path.home() / ".navig" / "obs-sessions"


def _session_dir_from_env(session_opt: str | None) -> Path:
    raw = session_opt or os.environ.get("NAVIG_OBS_SESSION")
    if not raw:
        fail(
            "no session given — pass --session <dir>, set NAVIG_OBS_SESSION, "
            "or start one with `navig obs session start`",
            2,
        )
    return Path(raw).expanduser()


def _load_session(session_dir: Path) -> dict[str, Any]:
    path = session_dir / "session.json"
    if not path.is_file():
        fail(f"no session.json in {session_dir} — `navig obs session start` first")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"unreadable session record {path}: {exc}")
    if data.get("contractVersion") != CONTRACT_VERSION:
        fail(f"session record is contract v{data.get('contractVersion')}, this command speaks v{CONTRACT_VERSION}")
    return data


def _save_session(session_dir: Path, data: dict[str, Any]) -> None:
    path = session_dir / "session.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _infer_lang(collection: str, explicit: str | None) -> str:
    if explicit:
        return explicit
    m = re.search(r"\((en|fr|ru)\)", collection)
    return m.group(1) if m else "en"


# ── session start ───────────────────────────────────────────────────────────
@session_app.command("start")
def session_start(
    dir_opt: Annotated[
        str | None,
        typer.Option("--dir", help="Session directory (default: ~/.navig/obs-sessions/<id>)."),
    ] = None,
    lang: Annotated[str | None, typer.Option("--lang", help="Show language: en|fr|ru (default: from collection name).")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """Open a session: anchor the recording clock with scene, collection and canvas."""
    if lang is not None and lang not in ("en", "fr", "ru"):
        fail(f"--lang must be en, fr or ru (got {lang!r})", 2)

    # One session per recording: the clock is the ACTIVE recording's, so an idle
    # OBS opens nothing (a later recording would inherit a stale session).
    status = request("GetRecordStatus") or {}
    if not status.get("outputActive"):
        fail("OBS is not recording — a session anchors the recording clock (`navig obs record start` first)")
    # Anchor to OBS's own recording start, the same clock markers' tOffset counts from.
    start_epoch = int(time.time() * 1000) - int(status.get("outputDuration") or 0)

    scene = (request("GetCurrentProgramScene") or {}).get("currentProgramSceneName", "")
    collection = (request("GetCurrentSceneCollection") or {}).get("currentSceneCollectionName", "")
    video = request("GetVideoInfo") or {}
    base_cx = int(video.get("baseCX") or 0)
    base_cy = int(video.get("baseCY") or 0)

    session_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
    session_dir = _sessions_root(dir_opt) / session_id
    try:
        session_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        fail(f"session dir already exists: {session_dir}")

    record: dict[str, Any] = {
        "contractVersion": CONTRACT_VERSION,
        "sessionId": session_id,
        "startEpoch": start_epoch,
        "scene": scene,
        "collection": collection,
        "lang": _infer_lang(collection, lang),
        "portrait": base_cy > base_cx > 0,  # orientation, not one preset
        "recordingPath": None,
        "markersFile": "markers.jsonl",
        "endEpoch": None,
        "showId": None,
    }
    _save_session(session_dir, record)
    (session_dir / "markers.jsonl").write_text("", encoding="utf-8")

    if as_json:
        emit({"session": str(session_dir), **record}, as_json=True)
        return
    ok(f"session {session_id} → {session_dir}")
    console.print(
        kv_table(
            "session",
            [
                ("scene", scene or "—"),
                ("collection", collection or "—"),
                ("lang", record["lang"]),
                ("canvas", f"{base_cx}x{base_cy}" + (" (portrait)" if record["portrait"] else "")),
            ],
        )
    )
    notice(f"next: navig obs marker <label> --session \"{session_dir}\"")


# ── marker ──────────────────────────────────────────────────────────────────
def marker(
    label: Annotated[str, typer.Argument(help="Marker label, e.g. character-cue.")],
    session: Annotated[str | None, typer.Option("--session", help="Session dir (or NAVIG_OBS_SESSION).")] = None,
    kind: Annotated[str, typer.Option("--kind", help=f"One of: {', '.join(KINDS)}.")] = "bookmark",
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """Append a marker to the session's recording clock (OBS must be recording)."""
    label = label.strip()
    if not label:
        fail("marker label must not be empty", 2)
    if kind not in KINDS:
        fail(f"--kind must be one of: {', '.join(KINDS)} (got {kind!r})", 2)

    session_dir = _session_dir_from_env(session)
    record = _load_session(session_dir)
    if record.get("endEpoch"):
        # A stale --session / NAVIG_OBS_SESSION would put a NEW recording's offsets on
        # this session's finalized timeline.
        fail(f"session {record.get('sessionId') or session_dir.name} is closed — "
             "start a new one (`navig obs session start`)")

    status = request("GetRecordStatus") or {}
    if not status.get("outputActive"):
        fail("OBS is not recording — markers need the recording clock (`navig obs record start` first)")
    t_offset = int(status.get("outputDuration") or 0) / 1000.0

    line = {
        "contractVersion": CONTRACT_VERSION,
        "tOffset": round(t_offset, 3),
        "wallClock": int(time.time() * 1000),
        "label": label,
        "kind": kind,
    }
    markers_path = session_dir / record.get("markersFile", "markers.jsonl")
    with markers_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False) + "\n")

    if as_json:
        emit(line, as_json=True)
        return
    ok(f"marker @{t_offset:.1f}s  {label} ({kind})")


# ── session stop ────────────────────────────────────────────────────────────
@session_app.command("stop")
def session_stop(
    session: Annotated[str | None, typer.Option("--session", help="Session dir (or NAVIG_OBS_SESSION).")] = None,
    recording: Annotated[
        str | None,
        typer.Option("--recording", help="Recording file path (default: newest file since startEpoch)."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """Close the session: endEpoch + the recording file, if one can be found."""
    session_dir = _session_dir_from_env(session)
    record = _load_session(session_dir)

    status = request("GetRecordStatus") or {}
    if status.get("outputActive"):
        fail("still recording — `navig obs record stop` first, then close the session")

    record["endEpoch"] = int(time.time() * 1000)

    if recording:
        record["recordingPath"] = str(Path(recording).expanduser())
    elif not record.get("recordingPath"):
        found = _find_recording(int(record["startEpoch"]))
        if found:
            record["recordingPath"] = found

    _save_session(session_dir, record)

    markers_path = session_dir / record.get("markersFile", "markers.jsonl")
    marker_count = 0
    if markers_path.is_file():
        marker_count = sum(1 for ln in markers_path.read_text(encoding="utf-8").splitlines() if ln.strip())

    duration_s = (record["endEpoch"] - record["startEpoch"]) / 1000.0
    if as_json:
        emit({"session": str(session_dir), "markers": marker_count, **record}, as_json=True)
        return
    ok(f"session {record['sessionId']} closed after {duration_s:.0f}s, {marker_count} marker(s)")
    console.print(
        kv_table(
            "session",
            [
                ("dir", str(session_dir)),
                ("recording", record.get("recordingPath") or "—"),
                ("markers", str(marker_count)),
            ],
        )
    )


# ── session archive ─────────────────────────────────────────────────────────
def _archive_root(to_opt: str | None) -> Path | None:
    raw = to_opt or os.environ.get("NAVIG_OBS_ARCHIVE")
    if not raw:
        try:
            from navig.config import get as cfg_get  # lazy: standalone has no navig

            raw = cfg_get("obs.archive_dir", None)
        except Exception:  # noqa: BLE001
            raw = None
    return Path(str(raw)).expanduser() if raw else None


@session_app.command("archive")
def session_archive(
    session: Annotated[str | None, typer.Option("--session", help="Session dir (or NAVIG_OBS_SESSION).")] = None,
    to: Annotated[
        str | None,
        typer.Option("--to", help="Archive root (default: obs.archive_dir / NAVIG_OBS_ARCHIVE). A share works."),
    ] = None,
    clip: Annotated[bool, typer.Option("--clip", help="Then cut one clip per marker (`navig video cut`).")] = False,
    pre: Annotated[float, typer.Option("--pre", help="Seconds kept before each marker.")] = 8.0,
    post: Annotated[float, typer.Option("--post", help="Seconds kept after each marker.")] = 20.0,
    kind: Annotated[
        list[str], typer.Option("--kind", help="Only clip these marker kinds (repeatable).")
    ] = [],  # noqa: B006
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False,
) -> None:
    """Copy a closed session to the archive — verified by sha256 — and plan its clips.

    Writes ``<archive>/<sessionId>/`` = recording + session.json + markers.jsonl
    + ``edl.json`` (one clip per marker, [t-pre, t+post]) + ``archive.json``.
    Nothing local is deleted. Re-running after a verified copy is a no-op.
    """
    from navig_obs.archive import ArchiveError, archive

    session_dir = _session_dir_from_env(session)
    _load_session(session_dir)
    root = _archive_root(to)
    if root is None:
        fail("no archive destination — pass --to <dir>, or `navig config set obs.archive_dir <dir>`", 2)
    bad = [k for k in kind if k not in KINDS]
    if bad:
        fail(f"unknown marker kind(s) {', '.join(bad)} — one of: {', '.join(KINDS)}", 2)
    try:
        result = archive(session_dir, root, pre=pre, post=post, kinds=set(kind) or None)
    except ArchiveError as exc:
        fail(str(exc))
    except OSError as exc:
        fail(f"archive failed: {exc}")

    cut: dict[str, Any] | None = None
    if clip and result["clips"]:
        import shutil
        import subprocess

        navig = shutil.which("navig")
        if navig is None:
            fail(f"archived, but `navig` is not on PATH to cut clips — run: navig video cut {result['edl']}")
        proc = subprocess.run([navig, "video", "cut", result["edl"], "--json"],
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        cut = {"exit": proc.returncode, "output": (proc.stdout or proc.stderr or "").strip()[-2000:]}
        if proc.returncode != 0:
            if as_json:
                emit({**result, "cut": cut}, as_json=True)
            fail(f"archived and verified, but cutting clips failed (exit {proc.returncode}) — "
                 f"re-run: navig video cut {result['edl']}")

    if as_json:
        emit({**result, "cut": cut}, as_json=True)
        return
    ok(f"archived {result['recording']} → {result['dest']} (sha256 verified, {result['bytes'] / 1e9:.2f} GB)")
    console.print(kv_table("archive", [
        ("markers", str(result["markers"])),
        ("clips planned", f"{result['clips']}  ({result['edl']})"),
        ("clips cut", "yes" if cut else f"no — add --clip, or: navig video cut {result['edl']}"),
    ]))


def _find_recording(start_epoch_ms: int) -> str | None:
    """Newest video file written at/after the session's start (best effort)."""
    directory = (request("GetRecordDirectory") or {}).get("recordDirectory")
    if not directory:
        return None
    root = Path(directory)
    if not root.is_dir():
        return None
    cutoff = (start_epoch_ms - 5000) / 1000.0  # 5 s of clock skew head-room
    candidates = [
        p
        for p in root.iterdir()
        if p.is_file() and p.suffix.lower() in VIDEO_SUFFIXES and p.stat().st_mtime >= cutoff
    ]
    if not candidates:
        return None
    return str(max(candidates, key=lambda p: p.stat().st_mtime))
