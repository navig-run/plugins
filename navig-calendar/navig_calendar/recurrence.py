"""Bounded expansion of a repeating calendar entry.

One rule, three guarantees:

* **Bounded.** A series is expanded only inside the window asked for, and never past
  ``limit`` instances — "every day forever" costs the same as "every day this week".
* **Wall-clock stable.** A weekly 09:00 meeting stays at 09:00 across a daylight-saving
  change: the rule is expanded on the wall clock the entry was written in, and the caller
  turns each wall-clock time into an instant afterwards.
* **Nothing is collapsed.** A rule this module cannot expand raises, so an import can
  report it instead of quietly keeping one occurrence of an annual series.

The rule maths is ``dateutil.rrule`` — the library ``icalendar`` itself depends on.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any

__all__ = ["RecurrenceError", "build_rule", "expand"]

DATE_FMT = "%Y-%m-%d"
WALL_FMT = "%Y-%m-%dT%H:%M:%S"
DEFAULT_LIMIT = 750

_UNTIL = re.compile(r"UNTIL=(\d{8})(T(\d{6})(Z?))?", re.IGNORECASE)


class RecurrenceError(ValueError):
    """The rule cannot be expanded. The message is safe to show."""


def _wall(value: str, all_day: bool) -> datetime:
    return datetime.strptime(value, DATE_FMT if all_day else WALL_FMT)


def _normalise_until(rrule: str, *, all_day: bool, tzid: str) -> str:
    """Rewrite UNTIL onto the same naive wall clock the series is expanded on.

    ``dateutil`` refuses an aware UNTIL next to a naive DTSTART, and a UTC UNTIL read as
    wall-clock time is off by the zone's offset — enough to drop or add the last instance.
    """

    def repl(match: re.Match[str]) -> str:
        day, _, clock, zulu = match.group(1), match.group(2), match.group(3), match.group(4)
        if all_day or not clock:
            return f"UNTIL={day}T235959"
        if zulu and tzid and tzid != "UTC":
            from zoneinfo import ZoneInfo  # noqa: PLC0415

            moment = datetime.strptime(day + clock, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
            local = moment.astimezone(ZoneInfo(tzid)).replace(tzinfo=None)
            return "UNTIL=" + local.strftime("%Y%m%dT%H%M%S")
        return f"UNTIL={day}T{clock}"

    return _UNTIL.sub(repl, rrule)


def build_rule(rrule: str, *, all_day: bool, start: str, tzid: str = "") -> Any:
    """The ``dateutil`` rule for one entry, anchored on its naive wall-clock start."""
    from dateutil.rrule import rrulestr  # noqa: PLC0415

    text = _normalise_until(rrule.strip(), all_day=all_day, tzid=tzid)
    try:
        return rrulestr(text, dtstart=_wall(start, all_day))
    except Exception as exc:  # noqa: BLE001 - one error type for every rejected rule
        raise RecurrenceError(str(exc)) from exc


def expand(
    event: Mapping[str, Any],
    lo: date,
    hi: date,
    *,
    limit: int = DEFAULT_LIMIT,
) -> list[dict[str, str]]:
    """Instances of ``event`` that touch the half-open day range ``[lo, hi)``.

    ``event`` carries ``all_day``, ``start``, ``end``, ``tzid``, ``rrule``, ``rdates`` and
    ``exdates`` as :class:`navig_calendar.snapshot.ParsedEvent` stores them. Each result is
    ``{"instance", "start", "end"}`` on the entry's own wall clock; ``instance`` is the
    original start and is the stable identity of that occurrence (a ``RECURRENCE-ID``
    names the same value). EXDATEs are already removed; overrides are the caller's to apply.
    """
    all_day = bool(event.get("all_day"))
    start = str(event["start"])
    end = str(event.get("end") or "")
    fmt = DATE_FMT if all_day else WALL_FMT
    first = _wall(start, all_day)
    length = (_wall(end, all_day) - first) if end else timedelta(0)
    if all_day and length < timedelta(days=1):
        length = timedelta(days=1)

    window_lo = datetime.combine(lo, datetime.min.time()) - length
    window_hi = datetime.combine(hi, datetime.min.time())
    excluded = {str(x) for x in (event.get("exdates") or ())}
    excluded |= {x[:10] for x in excluded} if all_day else set()

    moments: list[datetime] = []
    rrule = str(event.get("rrule") or "")
    if rrule:
        rule = build_rule(rrule, all_day=all_day, start=start, tzid=str(event.get("tzid") or ""))
        count = 0
        for moment in rule.xafter(window_lo, inc=True):
            if moment >= window_hi:
                break
            moments.append(moment)
            count += 1
            if count >= limit:
                break
    elif window_lo <= first < window_hi:
        moments.append(first)

    for raw in event.get("rdates") or ():
        try:
            extra = _wall(str(raw)[:10] if all_day else str(raw), all_day)
        except ValueError:
            continue  # an RDATE in the other shape (date vs date-time) names no instance
        if window_lo <= extra < window_hi:
            moments.append(extra)

    out: list[dict[str, str]] = []
    for moment in sorted(set(moments)):
        key = moment.strftime(fmt)
        if key in excluded:
            continue
        # The window test above is on the START; keep only instances that really touch it.
        if moment + length <= datetime.combine(lo, datetime.min.time()) and length > timedelta(0):
            continue
        out.append(
            {"instance": key, "start": key, "end": (moment + length).strftime(fmt) if end or all_day else ""}
        )
        if len(out) >= limit:
            break
    return out
