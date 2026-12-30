"""Alarms that survive a restart: one-shot or every day.

An alarm is stored as a wall-clock time (``"07:30"``) plus the next instant it is
due, under ``~/.navig/voice/alarms.json``. A one-shot alarm becomes ``done`` when
it fires; a daily alarm advances to the next day. Like timers, nothing here
sleeps — the listen loop or a cron-driven ``navig assistant alarms check`` pops what
is due and says it.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from navig_voice import paths
from navig_voice.locking import FileLock
from navig_voice.store import STATE_VERSION, read_json, write_json

KEEP_FINISHED = 20
MAX_ACTIVE_ALARMS = 25
REPEATS = ("once", "daily")


class PastTime(ValueError):
    """"Today at 7", said at noon."""


def now_local() -> datetime:
    return datetime.now().astimezone()


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def next_occurrence(now: datetime, hour: int, minute: int) -> datetime:
    """The next time the clock shows *hour*:*minute* (today if still ahead)."""
    candidate = on_day(now, 0, hour, minute)
    return candidate if candidate > now else on_day(now, 1, hour, minute)


def on_day(now: datetime, days: int, hour: int, minute: int) -> datetime:
    """*hour*:*minute* on the wall clock, *days* from today.

    The offset is that day's own: 8:00 stays 8:00 after the clocks change.
    """
    wall = datetime.combine(now.date() + timedelta(days=days), time(hour, minute))
    if now.utcoffset() == now.astimezone().utcoffset():
        return wall.astimezone()
    return wall.replace(tzinfo=now.tzinfo)  # a clock that is not this computer's


def parse_hhmm(text: str) -> tuple[int, int]:
    """``"07:30"`` → ``(7, 30)``. Raises ``ValueError`` when malformed."""
    parts = str(text or "").strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"not a HH:MM time: {text!r}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"not a HH:MM time: {text!r}")
    return hour, minute


@dataclass
class Alarm:
    """One alarm."""

    id: str
    label: str
    at: str
    repeat: str
    next_at: str
    state: str = "active"
    created_at: str = ""
    language: str = ""

    @property
    def due(self) -> datetime | None:
        try:
            parsed = datetime.fromisoformat(self.next_at)
        except (TypeError, ValueError):
            return None
        return parsed if parsed.tzinfo else parsed.astimezone()

    def time_tuple(self) -> tuple[int, int]:
        return parse_hhmm(self.at)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "at": self.at,
            "repeat": self.repeat,
            "next_at": self.next_at,
            "state": self.state,
            "created_at": self.created_at,
            "language": self.language,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Alarm":
        return cls(
            id=str(data.get("id") or ""),
            label=str(data.get("label") or "alarm"),
            at=str(data.get("at") or "00:00"),
            repeat=str(data.get("repeat") or "once"),
            next_at=str(data.get("next_at") or ""),
            state=str(data.get("state") or "active"),
            created_at=str(data.get("created_at") or ""),
            language=str(data.get("language") or ""),
        )


def _recent(alarms: list[Alarm]) -> list[Alarm]:
    """Everything still running, and the last few that are over."""
    over = [alarm for alarm in alarms if alarm.state != "active"]
    forgotten = {id(alarm) for alarm in over[:-KEEP_FINISHED]}
    return [alarm for alarm in alarms if id(alarm) not in forgotten]


@dataclass
class AlarmStore:
    """The alarm file. ``clock`` is injectable so tests never sleep."""

    path: Any = None
    clock: Any = None

    def __post_init__(self) -> None:
        if self.path is None:
            self.path = paths.alarms_path()
        if self.clock is None:
            self.clock = now_local

    def _now(self, now: datetime | None = None) -> datetime:
        return now or self.clock()

    def load(self) -> list[Alarm]:
        payload = read_json(self.path)
        raw = payload.get("alarms")
        if raw is None:
            return []
        if not isinstance(raw, list):
            from navig_voice.store import StateError

            raise StateError(f"{self.path}: 'alarms' must be a list")
        return [Alarm.from_dict(item) for item in raw if isinstance(item, dict)]

    def _lock(self) -> FileLock:
        """A speaker and the terminal may change the file at the same moment."""
        return FileLock(self.path.with_suffix(".lock"))

    def save(self, alarms: list[Alarm]) -> None:
        write_json(
            self.path,
            {"version": STATE_VERSION, "alarms": [alarm.as_dict() for alarm in _recent(alarms)]},
        )

    def list(self, *, active_only: bool = True) -> list[Alarm]:
        alarms = self.load()
        if active_only:
            alarms = [alarm for alarm in alarms if alarm.state == "active"]
        return sorted(alarms, key=lambda alarm: alarm.next_at)

    def set(
        self,
        hour: int,
        minute: int,
        *,
        repeat: str = "once",
        label: str = "",
        days: int | None = None,
        weekday: int | None = None,
        language: str = "",
    ) -> Alarm:
        """Create one alarm for the next *hour*:*minute*, for the one *days* from today, or for the
        next one on a *weekday* (Monday is 0)."""
        with self._lock():
            return self._set(hour, minute, repeat, label, days, weekday, language)

    def _set(self, hour: int, minute: int, repeat: str, label: str, days: int | None,
             weekday: int | None, language: str) -> Alarm:
        mode = str(repeat or "once").strip().lower()
        if mode not in REPEATS:
            raise ValueError(f"alarm repeat must be one of {', '.join(REPEATS)}")
        if not (0 <= int(hour) <= 23 and 0 <= int(minute) <= 59):
            raise ValueError("alarm time is out of range")
        if mode == "daily" and (days or weekday is not None):
            raise ValueError("a daily alarm cannot start on another day; leave the day out")
        alarms = self.load()
        active = [alarm for alarm in alarms if alarm.state == "active"]
        if len(active) >= MAX_ACTIVE_ALARMS:
            raise ValueError(f"there are already {MAX_ACTIVE_ALARMS} alarms set")
        moment = self._now()
        due = next_occurrence(moment, int(hour), int(minute))
        if weekday is not None and mode == "once":
            days = (weekday - moment.weekday()) % 7
            if on_day(moment, days, int(hour), int(minute)) <= moment:
                days += 7
        if days is not None and mode == "once":
            due = on_day(moment, days, int(hour), int(minute))
            if due <= moment:
                raise PastTime("that time is already over today")
        alarm = Alarm(
            id=f"a-{secrets.token_hex(3)}",
            label=(label or "alarm").strip()[:60],
            at=f"{int(hour):02d}:{int(minute):02d}",
            repeat=mode,
            next_at=_iso(due),
            created_at=_iso(moment),
            language=language,
        )
        alarms.append(alarm)
        self.save(alarms)
        return alarm

    def cancel(self, which: str = "") -> list[Alarm]:
        """Cancel the active alarms matching *which* (label/id substring, or HH:MM); empty → all."""
        with self._lock():
            return self._cancel(which)

    def _cancel(self, which: str) -> list[Alarm]:
        alarms = self.load()
        wanted = str(which or "").strip().casefold()
        cancelled: list[Alarm] = []
        for alarm in alarms:
            if alarm.state != "active":
                continue
            if wanted and wanted != alarm.at and wanted not in alarm.label.casefold() \
                    and wanted not in alarm.id.casefold():
                continue
            alarm.state = "cancelled"
            cancelled.append(alarm)
        if cancelled:
            self.save(alarms)
        return cancelled

    def pop_due(self, now: datetime | None = None) -> list[Alarm]:
        """Fire the due alarms: one-shot → done, daily → the next day's instant."""
        moment = self._now(now)
        if not any(a.state == "active" and a.due is not None and a.due <= moment for a in self.load()):
            return []  # asked every second: only a change takes the lock
        with self._lock():
            return self._pop_due(moment)

    def _pop_due(self, moment: datetime) -> list[Alarm]:
        alarms = self.load()
        fired: list[Alarm] = []
        changed = False
        for alarm in alarms:
            if alarm.state != "active":
                continue
            due = alarm.due
            if due is None or due > moment:
                continue
            fired.append(Alarm.from_dict(alarm.as_dict()))
            if alarm.repeat == "daily":
                alarm.next_at = _iso(next_occurrence(moment, *alarm.time_tuple()))
            else:
                alarm.state = "done"
            changed = True
        if changed:
            self.save(alarms)
        return fired

    def describe(self) -> dict[str, Any]:
        return {"path": str(self.path), "active": len(self.list())}
