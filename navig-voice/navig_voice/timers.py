"""Timers that survive a restart.

A timer is a small record under ``~/.navig/voice/timers.json``: when it was made,
how long it runs, when it is due and whether it has fired. The store never holds
a thread: the listen loop (or ``navig assistant timers check``, run from cron) asks
:meth:`TimerStore.pop_due` and speaks whatever comes back.

``$NAVIG_CONFIG_DIR`` moves the whole file, so a test or a second profile never
touches the operator's running timers.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from navig_voice import paths
from navig_voice.locking import FileLock
from navig_voice.store import STATE_VERSION, StateError, read_json, write_json

MAX_TIMER_SECONDS = 7 * 24 * 3600
KEEP_FINISHED = 20
MAX_ACTIVE_TIMERS = 50


def now_local() -> datetime:
    """The wall clock, timezone-aware (timers are about wall time)."""
    return datetime.now().astimezone()


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _parse_iso(text: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


@dataclass
class Timer:
    """One running timer."""

    id: str
    label: str
    seconds: int
    created_at: str
    due_at: str
    state: str = "active"
    language: str = ""

    @property
    def due(self) -> datetime | None:
        return _parse_iso(self.due_at)

    def remaining(self, now: datetime | None = None) -> int:
        """Seconds left, never negative."""
        due = self.due
        if due is None:
            return 0
        return max(0, int((due - (now or now_local())).total_seconds()))

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "seconds": self.seconds,
            "created_at": self.created_at,
            "due_at": self.due_at,
            "state": self.state,
            "language": self.language,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Timer":
        return cls(
            id=str(data.get("id") or ""),
            label=str(data.get("label") or "timer"),
            seconds=int(data.get("seconds") or 0),
            created_at=str(data.get("created_at") or ""),
            due_at=str(data.get("due_at") or ""),
            state=str(data.get("state") or "active"),
            language=str(data.get("language") or ""),
        )


def _recent(timers: list[Timer]) -> list[Timer]:
    """Everything still running, and the last few that are over."""
    over = [timer for timer in timers if timer.state != "active"]
    forgotten = {id(timer) for timer in over[:-KEEP_FINISHED]}
    return [timer for timer in timers if id(timer) not in forgotten]


@dataclass
class TimerStore:
    """The timer file. ``clock`` is injectable so tests never sleep."""

    path: Any = None
    clock: Any = None

    def __post_init__(self) -> None:
        if self.path is None:
            self.path = paths.timers_path()
        if self.clock is None:
            self.clock = now_local

    def _now(self, now: datetime | None = None) -> datetime:
        return now or self.clock()

    def now(self) -> datetime:
        """The store's clock — one reading for a list, so every row is consistent."""
        return self._now()

    def load(self) -> list[Timer]:
        payload = read_json(self.path)
        version = payload.get("version", STATE_VERSION)
        if version != STATE_VERSION:
            raise StateError(
                f"{self.path} has schema version {version!r}, this build reads "
                f"{STATE_VERSION} — update navig-voice"
            )
        raw = payload.get("timers")
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise StateError(f"{self.path}: 'timers' must be a list")
        return [Timer.from_dict(item) for item in raw if isinstance(item, dict)]

    def _lock(self) -> FileLock:
        """A speaker and the terminal may change the file at the same moment."""
        return FileLock(self.path.with_suffix(".lock"))

    def save(self, timers: list[Timer]) -> None:
        write_json(
            self.path,
            {"version": STATE_VERSION, "timers": [timer.as_dict() for timer in _recent(timers)]},
        )

    def list(self, *, active_only: bool = True, now: datetime | None = None) -> list[Timer]:
        timers = self.load()
        if active_only:
            moment = self._now(now)
            timers = [
                timer
                for timer in timers
                if timer.state == "active" and timer.remaining(moment) > 0
            ]
        return timers

    def set(self, seconds: int, label: str = "", *, language: str = "") -> Timer:
        """Create one timer. Raises ``ValueError`` for an unusable duration."""
        with self._lock():
            return self._set(seconds, label, language)

    def _set(self, seconds: int, label: str, language: str) -> Timer:
        total = int(seconds)
        if total <= 0:
            raise ValueError("a timer needs a positive duration")
        if total > MAX_TIMER_SECONDS:
            raise ValueError("a timer is limited to 7 days")
        timers = self.load()
        active = [timer for timer in timers if timer.state == "active"]
        if len(active) >= MAX_ACTIVE_TIMERS:
            raise ValueError(f"there are already {MAX_ACTIVE_TIMERS} timers running")
        moment = self._now()
        timer = Timer(
            id=f"t-{secrets.token_hex(3)}",
            label=(label or "timer").strip()[:60],
            seconds=total,
            created_at=_iso(moment),
            due_at=_iso(moment + timedelta(seconds=total)),
            language=language,
        )
        timers.append(timer)
        self.save(timers)
        return timer

    def cancel(self, which: str = "") -> list[Timer]:
        """Cancel the active timers matching *which* (label/id substring); empty → all."""
        with self._lock():
            return self._cancel(which)

    def _cancel(self, which: str) -> list[Timer]:
        timers = self.load()
        wanted = str(which or "").strip().casefold()
        cancelled: list[Timer] = []
        for timer in timers:
            if timer.state != "active":
                continue
            if wanted and wanted not in timer.label.casefold() and wanted not in timer.id.casefold():
                continue
            timer.state = "cancelled"
            cancelled.append(timer)
        if cancelled:
            self.save(timers)
        return cancelled

    def pop_due(self, now: datetime | None = None) -> list[Timer]:
        """Mark the due timers fired and return them — the announcement hook."""
        moment = self._now(now)
        if not any(t.state == "active" and t.due is not None and t.due <= moment for t in self.load()):
            return []  # asked every second: only a change takes the lock
        with self._lock():
            return self._pop_due(moment)

    def _pop_due(self, moment: datetime) -> list[Timer]:
        timers = self.load()
        fired: list[Timer] = []
        for timer in timers:
            due = timer.due
            if timer.state == "active" and due is not None and due <= moment:
                timer.state = "fired"
                fired.append(timer)
        if fired:
            self.save(timers)
        return fired

    def describe(self) -> dict[str, Any]:
        return {"path": str(self.path), "active": len(self.list())}
