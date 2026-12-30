"""Playback events: subscribe to the app's WebSocket, normalize, dedupe, optionally record.

The app pushes two raw events on ``GET /socket`` (authenticated with the pairing token):

    {"event": "track:change", "data": [<track record>]}
    {"event": "track:state",  "data": [<playback state record>]}

NAVIG normalizes them into semantic events and adds only transitions it can actually observe:

    track_changed       the current track changed (from track:change / a new state id)
    playback_started    playing false → true
    playback_paused     playing true → false, before the end of the track
    playback_finished   playing true → false, at the end of the track
    connection_lost     the WebSocket dropped
    connection_restored the WebSocket is back

``queue_changed`` and ``volume_changed`` are NOT emitted: the app pushes neither, and
deriving them from polling would be a guess. They are documented as unavailable rather than
invented (see the capability catalogue).

Capture is **opt-in** (``--record`` or ``NAVIG_YOUTUBE_MUSIC_RECORD_EVENTS=1``), bounded
(one JSONL file per day, pruned after 7 days, 5 MB cap per file) and lives under
``<NAVIG data>/youtube-music/events/``. The token never enters an event or a log.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Iterator

from . import SCHEMA_VERSION
from . import app as appmod
from . import state as statemod
from .errors import CONNECTION_LOST, MusicError

#: Semantic event types this transport can actually produce.
EVENT_TYPES = (
    "track_changed",
    "playback_started",
    "playback_paused",
    "playback_finished",
    "connection_lost",
    "connection_restored",
)

#: Retention policy for opt-in capture.
RETENTION_DAYS = 7
MAX_FILE_BYTES = 5 * 1024 * 1024
DEDUPE_WINDOW = 400

RECORD_ENV = "NAVIG_YOUTUBE_MUSIC_RECORD_EVENTS"


def utc_now() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


@dataclass
class Event:
    type: str
    data: dict[str, Any] = field(default_factory=dict)
    timestamp: str = field(default_factory=utc_now)
    sequence: int = 0
    source: str = "native-api:/socket"
    schema_version: str = SCHEMA_VERSION

    @property
    def id(self) -> str:
        digest = hashlib.sha1(
            json.dumps(
                [self.type, self.data.get("id"), self.data.get("track_id"), self.timestamp],
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        return digest[:16]

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "sequence": self.sequence,
            "type": self.type,
            "timestamp": self.timestamp,
            "source": self.source,
            "data": self.data,
        }


class EventNormalizer:
    """Turn raw app pushes into semantic events. Pure; the dedupe window is the only state."""

    def __init__(self) -> None:
        self._previous_state: dict[str, Any] | None = None
        self._previous_track_id: str = ""
        self._seen: list[str] = []

    # -- dedupe -------------------------------------------------------------

    def _is_duplicate(self, key: str) -> bool:
        if key in self._seen:
            return True
        self._seen.append(key)
        if len(self._seen) > DEDUPE_WINDOW:
            del self._seen[: len(self._seen) - DEDUPE_WINDOW]
        return False

    # -- normalization ------------------------------------------------------

    def feed(self, message: Any) -> list[Event]:
        """Normalize one raw WS message. Unknown/empty messages produce no events."""
        if not isinstance(message, dict):
            return []
        name = str(message.get("event") or "")
        payload = message.get("data")
        record = payload[0] if isinstance(payload, list) and payload else payload
        if name == "track:change" and isinstance(record, dict):
            return self._track_change(record)
        if name == "track:state" and isinstance(record, dict):
            return self._track_state(record)
        return []

    def _track_change(self, record: dict[str, Any]) -> list[Event]:
        video = record.get("video") or {}
        video_id = str(video.get("videoId") or record.get("id") or "")
        if not video_id:
            return []
        title = str(video.get("title") or "")
        key = f"track_changed:{video_id}:{title}"
        if self._is_duplicate(key):
            return []
        self._previous_track_id = video_id
        return [
            Event(
                type="track_changed",
                data={
                    "id": video_id,
                    "track_id": video_id,
                    "title": title,
                    "artist": str(video.get("author") or ""),
                    "album": str((record.get("music") or {}).get("album") or ""),
                    "duration_seconds": _int_or_none(
                        (record.get("meta") or {}).get("duration")
                        or video.get("lengthSeconds")
                    ),
                },
            )
        ]

    def _track_state(self, record: dict[str, Any]) -> list[Event]:
        video_id = str(record.get("id") or "")
        playing = bool(record.get("playing", False))
        progress = float(record.get("progress") or 0.0)
        duration = float(record.get("duration") or 0.0)
        previous = self._previous_state
        self._previous_state = {
            "id": video_id,
            "playing": playing,
            "progress": progress,
            "duration": duration,
        }
        events: list[Event] = []
        if (video_id and previous is not None and previous.get("id")
                and video_id != previous["id"]):
            # The WS sends state before/after change; announce each identity once.
            key = f"track_changed:{video_id}:"
            if not self._is_duplicate(key):
                self._previous_track_id = video_id
                events.append(
                    Event(
                        type="track_changed",
                        data={"id": video_id, "track_id": video_id, "title": "", "artist": ""},
                    )
                )
        if previous is None:
            if playing:
                events.append(
                    Event(type="playback_started", data=_state_data(record))
                )
            return events
        if not previous["playing"] and playing:
            events.append(Event(type="playback_started", data=_state_data(record)))
        elif previous["playing"] and not playing:
            finished = duration > 0 and progress >= max(0.0, duration - 2.0)
            kind = "playback_finished" if finished else "playback_paused"
            events.append(Event(type=kind, data=_state_data(record)))
        return events


def _state_data(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "track_id": str(record.get("id") or ""),
        "playing": bool(record.get("playing", False)),
        "progress_seconds": float(record.get("progress") or 0.0),
        "duration_seconds": float(record.get("duration") or 0.0),
        "percentage": float(record.get("percentage") or 0.0),
    }


def _int_or_none(value: Any) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


# ── the event log (opt-in, bounded) ─────────────────────────────────────────


class EventLog:
    """Append-only JSONL under the plugin's data dir, with a hard retention policy."""

    def __init__(self, root=None) -> None:
        self.root = root or statemod.events_dir()

    def files(self) -> list[Any]:
        try:
            return sorted(self.root.glob("events-*.jsonl"))
        except OSError:
            return []

    def append(self, event: Event) -> str:
        self.root.mkdir(parents=True, exist_ok=True)
        self.prune()
        # A file NAME answers "which day?" for a human reading the folder: local
        # calendar day, not the UTC instant (the guard test pins this distinction).
        day = date.today().strftime("%Y%m%d")
        path = self.root / f"events-{day}.jsonl"
        suffix = 1
        while path.exists() and path.stat().st_size >= MAX_FILE_BYTES:
            suffix += 1
            path = self.root / f"events-{day}-{suffix}.jsonl"
        line = json.dumps(event.as_dict(), ensure_ascii=False, sort_keys=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        return str(path)

    def prune(self, *, retention_days: int = RETENTION_DAYS) -> list[str]:
        """Delete capture files older than the retention window. Returns removed paths."""
        removed: list[str] = []
        cutoff = time.time() - retention_days * 86400
        for path in self.files():
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed.append(str(path))
            except OSError:
                continue
        return removed

    def read(self, *, since: str = "", limit: int = 1000) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for path in self.files():
            try:
                handle = path.open("r", encoding="utf-8")
            except OSError:
                continue
            with handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if since and str(row.get("timestamp") or "") < since:
                        continue
                    rows.append(row)
        rows.sort(key=lambda row: (row.get("timestamp") or "", row.get("sequence") or 0))
        return rows[-limit:] if limit else rows

    def stats(self) -> dict[str, Any]:
        files = self.files()
        total = 0
        for path in files:
            try:
                total += path.stat().st_size
            except OSError:
                continue
        return {
            "dir": str(self.root),
            "files": len(files),
            "bytes": total,
            "retention_days": RETENTION_DAYS,
            "max_file_bytes": MAX_FILE_BYTES,
        }

    def clear(self) -> list[str]:
        removed = []
        for path in self.files():
            try:
                path.unlink()
                removed.append(str(path))
            except OSError:
                continue
        return removed


def recording_enabled(flag: bool = False) -> bool:
    return bool(flag) or statemod.read_flag(RECORD_ENV, default=False)


# ── live subscription ───────────────────────────────────────────────────────

_WS_PATH = "/socket"


def observe_once(port: int, token: str, *, timeout: float = 6.0) -> list[dict[str, Any]]:
    """Connect, collect the app's initial pushes, disconnect. Read-only (used by selftest)."""
    events: list[dict[str, Any]] = []
    for event in _stream(port, token, stop_after_events=3, stop_after_s=timeout):
        events.append(event.as_dict())
    return events


def watch(
    port: int,
    token: str,
    *,
    duration: float | None = None,
    max_events: int | None = None,
    on_event: Callable[[Event], None] | None = None,
    record: bool = False,
    reconnect: bool = True,
    max_reconnects: int = 5,
) -> Iterator[Event]:
    """Yield semantic events until the duration/max is reached or the caller stops iterating."""
    started = time.monotonic()
    log = EventLog()
    normalizer = EventNormalizer()
    sequence = 0
    attempts = 0
    produce = 0
    while True:
        if duration is not None and time.monotonic() - started >= duration:
            return
        if max_events is not None and produce >= max_events:
            return
        if not appmod.tcp_accepts(port):
            raise MusicError(
                CONNECTION_LOST,
                f"the app's event socket is not reachable on 127.0.0.1:{port}",
                "The app was closed. Reopen it and retry (`navig music status`).",
            )
        connection = _connect(port, token)
        if connection is None:
            attempts += 1
            if not reconnect or attempts > max_reconnects:
                raise MusicError(
                    CONNECTION_LOST,
                    "could not open the app's event stream",
                    "Check `navig music doctor`: the API must be enabled and paired.",
                )
            yield _connection_event("connection_lost", attempts, sequence)
            sequence += 1
            time.sleep(min(8.0, 0.5 * (2 ** (attempts - 1))))
            continue
        if attempts:
            attempts = 0
            yield _connection_event("connection_restored", 0, sequence)
            sequence += 1
        ws = connection
        try:
            while True:
                if duration is not None and time.monotonic() - started >= duration:
                    return
                if max_events is not None and produce >= max_events:
                    return
                try:
                    raw = ws.recv(timeout=1.0)
                except TimeoutError:
                    continue
                except Exception as exc:  # noqa: BLE001 - the app dropped the socket
                    if not reconnect:
                        raise MusicError(CONNECTION_LOST, f"the event stream dropped: {exc}")
                    break
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                for event in normalizer.feed(message):
                    sequence += 1
                    event.sequence = sequence
                    if recording_enabled(record):
                        log.append(event)
                    if on_event is not None:
                        on_event(event)
                    produce += 1
                    yield event
                    if max_events is not None and produce >= max_events:
                        return
        finally:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
        if not reconnect:
            return
        attempts += 1
        if attempts > max_reconnects:
            raise MusicError(CONNECTION_LOST, "the app's event stream kept dropping")
        yield _connection_event("connection_lost", attempts, sequence)
        sequence += 1
        time.sleep(min(8.0, 0.5 * (2 ** (attempts - 1))))


def _connect(port: int, token: str):
    try:
        from websockets.sync.client import connect  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - declared dependency
        raise MusicError(CONNECTION_LOST, "the websockets package is required") from exc
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        return connect(
            f"ws://127.0.0.1:{port}{_WS_PATH}",
            additional_headers=headers,
            open_timeout=5,
            close_timeout=2,
            proxy=None,
            max_size=8 * 1024 * 1024,
        )
    except Exception:  # noqa: BLE001 - caller retries with backoff
        return None


def _connection_event(kind: str, attempt: int, sequence: int) -> Event:
    data: dict[str, Any] = {"attempt": attempt}
    if attempt:
        data["retry_in_seconds"] = min(8.0, 0.5 * (2 ** (attempt - 1)))
    event = Event(type=kind, data=data, sequence=sequence + 1)
    return event


def _stream(port: int, token: str, *, stop_after_events: int, stop_after_s: float):
    """Internal one-shot stream used by :func:`observe_once` (no reconnection)."""
    ws = _connect(port, token)
    if ws is None:
        raise MusicError(
            CONNECTION_LOST,
            "the app's event stream did not accept the connection",
            "Verify `navig music attach` succeeded and the API is enabled.",
        )
    normalizer = EventNormalizer()
    produced = 0
    deadline = time.monotonic() + stop_after_s
    try:
        while produced < stop_after_events and time.monotonic() < deadline:
            try:
                raw = ws.recv(timeout=max(0.1, deadline - time.monotonic()))
            except TimeoutError:
                break
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            for event in normalizer.feed(message):
                produced += 1
                yield event
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass
