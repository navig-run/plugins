"""The one place a calendar value becomes a moment, and a moment becomes a local day.

Stored values are deliberately not instants: an all-day entry is a *date*, a timed entry is
a *wall-clock time plus a zone*. Every conversion happens here, so the awkward cases are
decided once:

* **Spring gap** — 02:30 on the night the clocks go forward does not exist. It is read as
  the same moment one hour later on the wall (03:30), never dropped or duplicated.
* **Autumn fold** — 02:30 on the night the clocks go back happens twice. It is read as the
  FIRST one, always.
* **All-day** — a date stays that date in the viewer's zone, wherever the brain runs. It is
  never converted through UTC, so a host in another zone cannot move it to the day before.

Pure: no clock is read here; callers pass ``now``.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "DATE_FMT",
    "WALL_FMT",
    "day_bounds",
    "in_quiet_hours",
    "is_valid_zone",
    "local_day",
    "parse_clock",
    "system_zone_name",
    "to_instant",
    "to_utc_iso",
    "from_utc_iso",
    "wall_at",
    "zone",
]

DATE_FMT = "%Y-%m-%d"
WALL_FMT = "%Y-%m-%dT%H:%M:%S"
_UTC_FMT = "%Y-%m-%dT%H:%M:%SZ"


def is_valid_zone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False
    return True


def zone(name: str | None) -> tzinfo:
    """The zone for *name*; UTC for an empty or unknown one (never raises)."""
    if not name or name in ("UTC", "Z"):
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return timezone.utc


def system_zone_name() -> str:
    """The machine's IANA zone when it can be named, else ``"UTC"``.

    Only a *default* for a new profile — the user's chosen zone is stored in their
    preferences, so a brain that later moves to a UTC server keeps their days intact.
    """
    try:
        import tzlocal  # type: ignore[import-not-found]  # noqa: PLC0415

        name = tzlocal.get_localzone_name()
        if name and is_valid_zone(name):
            return str(name)
    except Exception:  # noqa: BLE001 - optional helper; fall through to the stdlib reading
        pass
    key = getattr(datetime.now().astimezone().tzinfo, "key", None)
    return str(key) if key and is_valid_zone(str(key)) else "UTC"


def to_instant(wall: datetime, tz: tzinfo) -> datetime:
    """A naive wall-clock time in *tz* as an aware UTC moment (gap and fold decided here)."""
    if wall.tzinfo is not None:
        return wall.astimezone(timezone.utc)
    aware = wall.replace(tzinfo=tz, fold=0)
    # A wall time inside the spring gap round-trips to a different wall time. zoneinfo
    # resolves fold=0 with the pre-change offset, which is exactly "one hour later on the
    # wall" once expressed in the new offset — so the UTC value is already the right one.
    return aware.astimezone(timezone.utc)


def wall_at(moment: datetime, tz: tzinfo) -> datetime:
    """An aware moment as the naive wall clock of *tz*."""
    return moment.astimezone(tz).replace(tzinfo=None)


def local_day(moment: datetime, tz: tzinfo) -> date:
    return moment.astimezone(tz).date()


def day_bounds(day: date, tz: tzinfo) -> tuple[datetime, datetime]:
    """The UTC moments a local day starts and ends (23 or 25 hours apart on DST days)."""
    start = to_instant(datetime.combine(day, time.min), tz)
    end = to_instant(datetime.combine(day + timedelta(days=1), time.min), tz)
    return start, end


def to_utc_iso(moment: datetime) -> str:
    """Stored form of an instant: second precision, ``Z`` suffix, sortable as text."""
    return moment.astimezone(timezone.utc).strftime(_UTC_FMT)


def from_utc_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def parse_clock(value: str | None, default: str) -> time:
    """``"09:00"`` → ``time(9, 0)``; an unreadable value falls back to *default*."""
    for candidate in (value, default):
        try:
            hh, mm = str(candidate).strip().split(":", 1)
            return time(int(hh) % 24, int(mm) % 60)
        except (ValueError, AttributeError):
            continue
    return time(9, 0)


def in_quiet_hours(local: datetime, start: time, end: time) -> bool:
    """Whether a local wall-clock moment falls inside the quiet window (may wrap midnight)."""
    now = local.time().replace(tzinfo=None)
    if start == end:
        return False
    if start < end:
        return start <= now < end
    return now >= start or now < end


def quiet_end(local: datetime, start: time, end: time) -> datetime:
    """The next local wall-clock moment the quiet window is over (naive, same zone)."""
    naive = local.replace(tzinfo=None)
    candidate = datetime.combine(naive.date(), end)
    if candidate <= naive:
        candidate += timedelta(days=1)
    return candidate
