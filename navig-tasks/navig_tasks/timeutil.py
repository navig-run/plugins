"""Time helpers shared by the store, engine, review and CLI.

Times are stored as UTC ISO-8601 strings with the same shape core's
``navig.store.base.utcnow`` writes (``…T…:…:….……Z``) so lexicographic
comparisons stay valid. Everything a person types is interpreted in **their**
local zone, then converted, which is the only way ``--due "tomorrow 09:00"``
means the morning the operator expects.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone

_DURATION = re.compile(
    r"^\s*(?:in\s+)?(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|"
    r"h|hr|hrs|hour|hours|d|day|days|w|week|weeks)\s*$",
    re.IGNORECASE,
)

_UNIT_SECONDS = {
    "s": "seconds",
    "m": "minutes",
    "h": "hours",
    "d": "days",
    "w": "weeks",
}

_AT = re.compile(
    r"^(today|tomorrow)\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$",
    re.IGNORECASE,
)

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def utcnow() -> datetime:
    """The current time, aware and in UTC."""
    return datetime.now(timezone.utc)


def iso(moment: datetime | None = None) -> str:
    """Store shape: ``2026-10-21T12:00:00.000000Z`` (UTC)."""
    value = moment or utcnow()
    return as_utc(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def as_utc(moment: datetime) -> datetime:
    """A naive datetime is a local wall-clock time; return it as aware UTC."""
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.astimezone(timezone.utc)


def parse_iso(text: str | None) -> datetime | None:
    """Parse a stored ISO value; ``None`` for empty or malformed input."""
    if not text:
        return None
    try:
        value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return as_utc(value)


def parse_duration(text: str | None, default: str = "1d") -> timedelta:
    """``1d`` · ``2h`` · ``30m`` · ``in 3 days`` → a timedelta.

    Raises ``ValueError`` with the accepted forms, because a silently wrong
    snooze is worse than a refusal.
    """
    raw = (text or default or "1d").strip()
    match = _DURATION.match(raw)
    if not match:
        raise ValueError(
            f"not a duration: {raw!r} — use 30m, 2h, 1d, 1w or 'in 3 days'"
        )
    amount = int(match.group(1))
    unit = match.group(2).lower()[0]
    return timedelta(**{_UNIT_SECONDS[unit]: amount})


def _local_at(day: date, hour: int, minute: int) -> datetime:
    return datetime.combine(day, time(hour=hour, minute=minute)).astimezone()


def _end_of_local_day(moment: datetime) -> datetime:
    local = as_utc(moment).astimezone()
    return _local_at(local.date(), 23, 59)


def parse_when(text: str | None, *, now: datetime | None = None) -> datetime | None:
    """A due/snooze moment the operator typed → aware UTC; ``None`` for empty.

    Accepted: ``today`` · ``tomorrow`` · ``tomorrow 09:00`` · ``in 3 days`` ·
    ``3d`` · ``2026-10-25`` · ``2026-10-25 09:00`` · ``2026-10-25T09:00Z``.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    moment = now or utcnow()
    lower = raw.lower()
    if lower == "now":
        return moment
    if lower == "today":
        return _end_of_local_day(moment)
    if lower == "tomorrow":
        local = as_utc(moment).astimezone()
        return _local_at(local.date() + timedelta(days=1), 9, 0)

    at = _AT.match(lower)
    if at:
        local = as_utc(moment).astimezone()
        day = local.date() + (timedelta(days=1) if at.group(1).lower() == "tomorrow" else timedelta())
        hour = int(at.group(2))
        minute = int(at.group(3) or 0)
        ampm = (at.group(4) or "").lower()
        if ampm == "pm" and hour != 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"not a time of day: {raw!r}")
        return _local_at(day, hour, minute)

    if _DURATION.match(raw):
        return moment + parse_duration(raw)

    if _DATE_ONLY.match(raw):
        try:
            day = date.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError(f"not a date: {raw!r}") from exc
        return _local_at(day, 9, 0)

    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            f"not a time: {raw!r} — use today, tomorrow 09:00, in 3 days, "
            "2026-10-25 or 2026-10-25 09:00"
        ) from exc
    return as_utc(parsed)


def human_when(moment: datetime | None, *, now: datetime | None = None) -> str:
    """``in 2d`` · ``3h overdue`` · ``today 18:00`` — compact review copy."""
    if moment is None:
        return "no due date"
    current = now or utcnow()
    delta = as_utc(moment) - as_utc(current)
    seconds = int(delta.total_seconds())
    if abs(seconds) < 60:
        return "now" if seconds >= 0 else "just overdue"
    if abs(seconds) < 3600:
        amount = max(1, abs(seconds) // 60)
        unit = "min"
    elif abs(seconds) < 86400:
        amount = abs(seconds) // 3600
        unit = "h"
    else:
        amount = abs(seconds) // 86400
        unit = "d"
    if seconds >= 0:
        return f"in {amount}{unit}"
    return f"{amount}{unit} overdue"


def day_key(moment: datetime | None = None) -> str:
    """Local calendar day, used in card keys and brief filenames."""
    return as_utc(moment or utcnow()).astimezone().strftime("%Y-%m-%d")


__all__ = [
    "as_utc",
    "day_key",
    "human_when",
    "iso",
    "parse_duration",
    "parse_iso",
    "parse_when",
    "utcnow",
]
