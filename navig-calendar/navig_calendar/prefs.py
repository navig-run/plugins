"""What the user chose: the agent's mode, their clock, their limits and their destinations.

Everything proactive is opt-in. A profile that has never been set up has ``mode = "off"``
and no outbound destination, so importing a calendar sends nothing until the user says so.

Pure: normalisation and the questions asked of a preference set. Persistence is the store's.
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any

from navig_sdk.host import coerce_bool

from navig_calendar import timecalc

__all__ = [
    "COACH_MODES",
    "DEFAULTS",
    "MODES",
    "PrefsError",
    "calendar_paused",
    "coaching_paused",
    "normalise",
    "quiet_window",
    "with_defaults",
]

MODES = ("off", "reminders", "coach", "coach_research")
COACH_MODES = ("coach", "coach_research")
#: Read-only context the coach may consult, each one switched on by the user: their own
#: notes on what helped, and the web (for entries that are not private).
SOURCES = ("notes", "web")

DEFAULTS: dict[str, Any] = {
    "mode": "off",
    "onboarded": False,
    "timezone": "",  # "" = not chosen yet: the machine's zone is offered, never assumed silently
    "language": "",  # "" = follow the brain's language
    "briefing_time": "09:00",
    "checkin_time": "14:30",
    "checkin_enabled": True,
    "review_time": "20:30",
    "review_enabled": True,
    "weekly_enabled": True,
    "weekly_day": 6,  # Monday = 0 … Sunday = 6
    "quiet_start": "22:00",
    "quiet_end": "08:00",
    "daily_cap": 3,
    "catchup_hours": 6,
    "event_lead_minutes": 30,
    "feed": True,
    "telegram": False,
    "sources": [],
    "show_planner": True,
    "paused_until": "",
    "pauses": [],
    "stopped": False,
    "renew_after_plan_end": False,
}

_CLOCK_KEYS = ("briefing_time", "checkin_time", "review_time", "quiet_start", "quiet_end")
_BOOL_KEYS = (
    "onboarded", "checkin_enabled", "review_enabled", "weekly_enabled", "feed", "telegram",
    "show_planner", "stopped", "renew_after_plan_end",
)


class PrefsError(ValueError):
    """A preference value the calendar refuses. The message is safe to show."""


def _clock(value: Any, key: str) -> str:
    text = str(value or "").strip()
    try:
        hh, mm = text.split(":", 1)
        parsed = time(int(hh), int(mm))
    except (ValueError, TypeError) as exc:
        raise PrefsError(f"{key} must be a time like 09:00") from exc
    return parsed.strftime("%H:%M")


def _iso_day(value: Any, key: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError as exc:
        raise PrefsError(f"{key} must be a date like 2027-08-24") from exc


def with_defaults(stored: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(DEFAULTS)
    out.update({k: v for k, v in (stored or {}).items() if k in DEFAULTS})
    out["sources"] = [s for s in (out.get("sources") or []) if s in SOURCES]
    out["pauses"] = [p for p in (out.get("pauses") or []) if isinstance(p, dict)]
    return out


def normalise(patch: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any]:
    """*current* with *patch* applied and validated. Unknown keys are refused, not dropped —
    a typo in a setting must not look like it was saved."""
    out = with_defaults(current)
    for key, value in (patch or {}).items():
        if key not in DEFAULTS:
            raise PrefsError(f"unknown setting: {key}")
        if key == "mode":
            if value not in MODES:
                raise PrefsError(f"mode must be one of: {', '.join(MODES)}")
            out[key] = value
        elif key == "timezone":
            name = str(value or "").strip()
            if name and not timecalc.is_valid_zone(name):
                raise PrefsError(f"unknown time zone: {name}")
            out[key] = name
        elif key == "language":
            out[key] = str(value or "").strip().lower()[:8]
        elif key in _CLOCK_KEYS:
            out[key] = _clock(value, key)
        elif key in _BOOL_KEYS:
            # navig's one truth table for a stored boolean ("false" is false, "on" is true).
            out[key] = coerce_bool(value, default=False)
        elif key == "weekly_day":
            day = int(value)
            if not 0 <= day <= 6:
                raise PrefsError("weekly_day is 0 (Monday) to 6 (Sunday)")
            out[key] = day
        elif key == "daily_cap":
            cap = int(value)
            if not 0 <= cap <= 12:
                raise PrefsError("daily_cap is between 0 and 12")
            out[key] = cap
        elif key == "catchup_hours":
            hours = int(value)
            if not 0 <= hours <= 24:
                raise PrefsError("catchup_hours is between 0 and 24")
            out[key] = hours
        elif key == "event_lead_minutes":
            minutes = int(value)
            if not 0 <= minutes <= 24 * 60:
                raise PrefsError("event_lead_minutes is between 0 and 1440")
            out[key] = minutes
        elif key == "sources":
            items = value if isinstance(value, list) else []
            bad = [s for s in items if s not in SOURCES]
            if bad:
                raise PrefsError(f"unknown source(s): {', '.join(map(str, bad))}")
            out[key] = list(dict.fromkeys(items))
        elif key == "paused_until":
            out[key] = _iso_day(value, key)
        elif key == "pauses":
            pauses = []
            for item in value if isinstance(value, list) else []:
                if not isinstance(item, dict):
                    raise PrefsError("each pause is an object with from and to")
                first, last = _iso_day(item.get("from"), "from"), _iso_day(item.get("to"), "to")
                if not first or not last or last < first:
                    raise PrefsError("a pause needs a from date and a to date on or after it")
                pauses.append(
                    {
                        "calendar_id": str(item.get("calendar_id") or ""),
                        "from": first,
                        "to": last,
                        "label": str(item.get("label") or "")[:80],
                    }
                )
            out[key] = pauses[:50]
    return out


def quiet_window(prefs: dict[str, Any]) -> tuple[time, time]:
    return (
        timecalc.parse_clock(prefs.get("quiet_start"), DEFAULTS["quiet_start"]),
        timecalc.parse_clock(prefs.get("quiet_end"), DEFAULTS["quiet_end"]),
    )


def coaching_paused(prefs: dict[str, Any], local_day: date) -> bool:
    """Whether every proactive message is held on *local_day* (stop, or a global pause)."""
    if prefs.get("stopped"):
        return True
    until = str(prefs.get("paused_until") or "")
    return bool(until) and local_day.isoformat() <= until


def calendar_paused(prefs: dict[str, Any], calendar_id: str, local_day: date) -> bool:
    """Whether one calendar's entries are left out of coaching on *local_day*.

    The entries stay in the agenda — a holiday pauses the nudging, not the plan.
    """
    day = local_day.isoformat()
    for pause in prefs.get("pauses") or []:
        target = pause.get("calendar_id") or ""
        if target and target != calendar_id:
            continue
        if str(pause.get("from")) <= day <= str(pause.get("to")):
            return True
    return False


def local_now(prefs: dict[str, Any], now_utc: datetime) -> datetime:
    """*now* on the user's own clock (aware)."""
    return now_utc.astimezone(timecalc.zone(prefs.get("timezone") or timecalc.system_zone_name()))
