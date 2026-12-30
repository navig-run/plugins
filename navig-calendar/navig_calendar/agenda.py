"""The calendar service — the ONE path every surface uses.

NAVIG OS, Telegram, the CLI and the agent's tools all call the functions here; none of them
touches the store. That is what makes "snooze it in Telegram, see it in the OS" true rather
than hoped for: there is one state, one revision counter and one place a rule is enforced.

The model, in three sentences. A **calendar** holds **events** exactly as their source wrote
them. An **occurrence** is one event on one day (the only one, or one instance of a series)
and has a stable key. What the user does to an occurrence — done, started, blocked, a move,
a snooze, a note — is a **commitment** laid over it, so a read-only source is never rewritten
and a re-import keeps every one of them.

Every function takes the ``principal`` it acts for. Callers resolve that server-side from an
authenticated request (:mod:`navig_calendar.identity`); it is never taken from a payload.
"""

from __future__ import annotations

import logging
import threading
import time as _time
from datetime import date, datetime, timedelta, timezone
from pathlib import PurePath
from typing import Any

from navig_calendar import prefs as prefs_mod
from navig_calendar import timecalc
from navig_calendar.snapshot import ParsedCalendar, SnapshotError, parse_ics
from navig_calendar.store import OPEN_END, CalendarStore, get_store, new_id

logger = logging.getLogger(__name__)

__all__ = [
    "ACTIONS",
    "CalendarError",
    "Conflict",
    "Forbidden",
    "NotFound",
    "STATUSES",
    "act",
    "calendars",
    "commit_import",
    "create_event",
    "delete_event",
    "get_prefs",
    "occurrence",
    "occurrences",
    "preview_import",
    "remove_calendar",
    "rollback_import",
    "set_prefs",
    "update_calendar",
    "update_event",
]

STATUSES = ("planned", "started", "partial", "blocked", "done", "skipped", "dropped")
OPEN_STATUSES = ("planned", "started", "partial", "blocked")
ACTIONS = (
    "done", "started", "partial", "blocked", "skip", "drop", "reopen", "snooze", "unsnooze",
    "move", "unmove", "note", "progress", "next_step",
)
PREVIEW_TTL_S = 15 * 60
MAX_PREVIEWS = 8
MAX_RANGE_DAYS = 800
PALETTE = ("#4f8cff", "#2fb67c", "#e0913a", "#c264d6", "#e0575b", "#35b3c4", "#8b93a1")
PLANNER_CALENDAR = "planner"


class CalendarError(ValueError):
    """A request the calendar refuses — the message is safe to show the person."""

    code = "bad_request"


class NotFound(CalendarError):
    code = "not_found"


class Forbidden(CalendarError):
    code = "forbidden"


class Conflict(CalendarError):
    """The occurrence changed since the caller last read it."""

    code = "conflict"

    def __init__(self, message: str, current: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.current = current


# ── plumbing ─────────────────────────────────────────────────────────────────

_PREVIEWS: dict[str, dict[str, Any]] = {}
_PREVIEW_LOCK = threading.Lock()
_LISTENERS: list[Any] = []


def _store() -> CalendarStore:
    return get_store()


def add_listener(callback: Any) -> None:
    """Call ``callback(kind, payload)`` after every change (live refresh, watcher wake-up)."""
    if callback not in _LISTENERS:
        _LISTENERS.append(callback)


def _emit(kind: str, **payload: Any) -> None:
    for callback in list(_LISTENERS):
        try:
            callback(kind, payload)
        except Exception:  # noqa: BLE001 - a refresh hint is never worth failing a write
            logger.debug("calendar listener failed", exc_info=True)


def _utc_now() -> datetime:
    """The one clock read of this module — tests replace it."""
    return datetime.now(timezone.utc)


def _require_principal(principal: str) -> str:
    if not principal or not isinstance(principal, str):
        raise Forbidden("no identity is bound to this request")
    return principal


# ── preferences ──────────────────────────────────────────────────────────────


def get_prefs(principal: str) -> dict[str, Any]:
    """The user's settings with defaults filled in, plus ``revision``.

    A profile that never chose a zone reads the machine's as ``timezone_effective`` — offered,
    not silently adopted: ``timezone`` stays empty until the user confirms it.
    """
    _require_principal(principal)
    stored = _store().get_prefs(principal)
    data = prefs_mod.with_defaults(stored[0] if stored else None)
    data["revision"] = stored[1] if stored else 0
    data["timezone_effective"] = data["timezone"] or timecalc.system_zone_name()
    return data


def set_prefs(principal: str, patch: dict[str, Any], *, expected_revision: int | None = None) -> dict[str, Any]:
    _require_principal(principal)
    stored = _store().get_prefs(principal)
    if expected_revision is not None and stored is not None and stored[1] != expected_revision:
        raise Conflict("these settings changed elsewhere — reload and try again", get_prefs(principal))
    clean = {k: v for k, v in (patch or {}).items() if k not in ("revision", "timezone_effective")}
    try:
        data = prefs_mod.normalise(clean, stored[0] if stored else None)
    except prefs_mod.PrefsError as exc:
        raise CalendarError(str(exc)) from exc
    _store().put_prefs(principal, data)
    _emit("prefs", principal=principal)
    return get_prefs(principal)


def user_zone(principal: str) -> Any:
    return timecalc.zone(get_prefs(principal)["timezone_effective"])


# ── calendars ────────────────────────────────────────────────────────────────


def _calendar_view(calendar: dict[str, Any], store: CalendarStore) -> dict[str, Any]:
    out = {
        k: calendar[k]
        for k in (
            "id", "name", "color", "kind", "scope", "actionable", "notify", "shared", "visible",
            "timezone", "source_name", "revision", "created_at", "updated_at",
        )
    }
    out["read_only"] = calendar["kind"] != "local"
    out["events"] = store.count_events(calendar["principal"], calendar["id"])
    return out


def calendars(principal: str) -> list[dict[str, Any]]:
    _require_principal(principal)
    store = _store()
    return [_calendar_view(c, store) for c in store.list_calendars(principal)]


def update_calendar(principal: str, calendar_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    _require_principal(principal)
    store = _store()
    if store.get_calendar(principal, calendar_id) is None:
        raise NotFound("no such calendar")
    allowed = {"name", "color", "actionable", "notify", "shared", "visible", "timezone", "scope"}
    clean = {k: v for k, v in (fields or {}).items() if k in allowed}
    if "name" in clean:
        clean["name"] = str(clean["name"] or "").strip()[:80] or "Calendar"
    if clean.get("timezone") and not timecalc.is_valid_zone(str(clean["timezone"])):
        raise CalendarError(f"unknown time zone: {clean['timezone']}")
    if "scope" in clean:
        scope = str(clean["scope"] or "personal")
        if scope != "personal" and not scope.startswith("space:"):
            raise CalendarError("scope is 'personal' or 'space:<id>'")
        clean["scope"] = scope
    store.update_calendar(principal, calendar_id, clean)
    _emit("calendar", principal=principal, calendar_id=calendar_id)
    return _calendar_view(store.get_calendar(principal, calendar_id) or {}, store)


def remove_calendar(principal: str, calendar_id: str) -> None:
    """Remove a calendar and its events. Commitments are kept, so re-importing the same
    file brings every status back."""
    _require_principal(principal)
    store = _store()
    if store.get_calendar(principal, calendar_id) is None:
        raise NotFound("no such calendar")
    with store.tx() as conn:
        store.remove_calendar(conn, principal, calendar_id)
    _emit("calendar", principal=principal, calendar_id=calendar_id, removed=True)


def has_calendars(principal: str | None = None) -> bool:
    """Whether there is anything for the watcher to look at."""
    store = _store()
    people = [principal] if principal else store.principals()
    return any(store.list_calendars(p) for p in people)


# ── day spans ────────────────────────────────────────────────────────────────


def _index_days(event: dict[str, Any]) -> tuple[str, str]:
    """The inclusive day span an event row can possibly touch — the range index."""
    start_day = date.fromisoformat(str(event["start"])[:10])
    if event.get("rrule") or event.get("rdates"):
        return (start_day - timedelta(days=1)).isoformat(), OPEN_END
    end = str(event.get("end") or "")
    if event.get("all_day"):
        last = date.fromisoformat(end) - timedelta(days=1) if end else start_day
        return start_day.isoformat(), max(last, start_day).isoformat()
    last = date.fromisoformat(end[:10]) if end else start_day
    # A timed entry can land on the neighbouring day in the viewer's zone.
    return (start_day - timedelta(days=1)).isoformat(), (max(last, start_day) + timedelta(days=1)).isoformat()


def _compact(instance: str) -> str:
    return instance.replace("-", "").replace(":", "")


def occ_key(event_id: str, instance: str = "") -> str:
    return f"{event_id}~{_compact(instance)}" if instance else event_id


def split_key(key: str) -> tuple[str, str]:
    event_id, _, instance = str(key or "").partition("~")
    return event_id, instance


def _instance_from_compact(compact: str) -> str:
    if len(compact) == 8:
        return f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"
    if len(compact) == 15 and compact[8] == "T":
        return (
            f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}T{compact[9:11]}:{compact[11:13]}:{compact[13:15]}"
        )
    raise NotFound("unreadable occurrence key")


# ── occurrences ──────────────────────────────────────────────────────────────


def _instances(event: dict[str, Any], lo: date, hi: date, overrides: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """``(instance, effective_event)`` for one row inside ``[lo, hi)`` on its own wall clock."""
    if not (event.get("rrule") or event.get("rdates")):
        return [("", event)]
    try:
        from navig_calendar.recurrence import expand  # noqa: PLC0415

        raw = expand(event, lo, hi)
    except Exception:  # noqa: BLE001 - a series that cannot be expanded shows its first day
        logger.warning("calendar: could not expand series %s", event.get("id"), exc_info=True)
        return [("", event)]
    by_instance = {o["recurrence_id"]: o for o in overrides}
    out: list[tuple[str, dict[str, Any]]] = []
    for item in raw:
        override = by_instance.get(item["instance"])
        if override is not None:
            if str(override.get("status") or "").upper() == "CANCELLED":
                continue
            effective = dict(override)
            effective["id"] = event["id"]
            effective["calendar_id"] = event["calendar_id"]
            out.append((item["instance"], effective))
            continue
        effective = dict(event)
        effective["start"], effective["end"] = item["start"], item["end"]
        out.append((item["instance"], effective))
    return out


def _present(
    event: dict[str, Any],
    instance: str,
    calendar: dict[str, Any],
    commitment: dict[str, Any] | None,
    tz: Any,
) -> dict[str, Any]:
    """One occurrence as every client receives it — local days computed HERE, on the brain,
    so a phone in another zone groups by the user's day and not its own."""
    key = occ_key(event["id"], instance)
    commitment = commitment or {}
    moved_to = commitment.get("moved_to") or ""
    all_day = bool(event["all_day"])
    out: dict[str, Any] = {
        "key": key,
        "event_id": event["id"],
        "calendar_id": calendar["id"],
        "calendar": calendar["name"],
        "color": calendar["color"],
        "title": event["title"],
        "description": event.get("description") or "",
        "location": event.get("location") or "",
        "all_day": all_day,
        "transparent": bool(event.get("transparent")),
        "private": str(event.get("klass") or "PUBLIC").upper() != "PUBLIC",
        "recurring": bool(instance),
        "source": calendar["kind"],
        "read_only": calendar["kind"] != "local",
        "actionable": bool(calendar["actionable"]),
        "notify": bool(calendar["notify"]),
        "status": commitment.get("status") or "planned",
        "progress": commitment.get("progress") or "",
        "blocker": commitment.get("blocker") or "",
        "next_step": commitment.get("next_step") or "",
        "note": commitment.get("note") or "",
        "postponed": int(commitment.get("postponed") or 0),
        "snoozed_until": commitment.get("snooze_until") or None,
        "revision": int(commitment.get("revision") or 0),
        "source_rev": int(event.get("source_rev") or 1),
        "moved_from": None,
    }
    if all_day:
        first = date.fromisoformat(str(event["start"]))
        end = str(event.get("end") or "")
        days = max(1, (date.fromisoformat(end) - first).days) if end else 1
        if moved_to:
            out["moved_from"] = first.isoformat()
            first = date.fromisoformat(moved_to[:10])
        out.update(
            date=first.isoformat(),
            end_date=(first + timedelta(days=days - 1)).isoformat(),
            start=None, end=None, start_utc=None, end_utc=None, tz="",
        )
        return out

    # A zoned time is read in its zone. A floating one is read on the calendar's declared
    # clock when the file named one, else on the viewer's own wall clock.
    zone_name = event.get("tzid") or calendar.get("timezone")
    source_zone = timecalc.zone(zone_name) if zone_name else tz
    start = timecalc.to_instant(datetime.strptime(str(event["start"]), timecalc.WALL_FMT), source_zone)
    end_raw = str(event.get("end") or "")
    end = timecalc.to_instant(datetime.strptime(end_raw, timecalc.WALL_FMT), source_zone) if end_raw else start
    if moved_to and "T" in moved_to:
        length = end - start
        out["moved_from"] = start.astimezone(tz).isoformat()
        start = timecalc.to_instant(datetime.strptime(moved_to, timecalc.WALL_FMT), tz)
        end = start + length
    local_start, local_end = start.astimezone(tz), end.astimezone(tz)
    out.update(
        date=local_start.date().isoformat(),
        end_date=local_end.date().isoformat(),
        start=local_start.isoformat(),
        end=local_end.isoformat(),
        start_utc=timecalc.to_utc_iso(start),
        end_utc=timecalc.to_utc_iso(end),
        tz=str(getattr(tz, "key", "UTC")),
    )
    return out


def _visible_calendars(principal: str, view: str, calendar_ids: list[str] | None) -> dict[str, dict[str, Any]]:
    """The calendars a view may read.

    ``personal`` is the owner's own agenda: every calendar they left visible. ``space:<id>``
    is a shared workspace: only calendars placed in that space AND marked shared — a private
    calendar is never reachable from a shared view, whatever ids the caller asks for.
    """
    out: dict[str, dict[str, Any]] = {}
    for calendar in _store().list_calendars(principal):
        if calendar_ids is not None and calendar["id"] not in calendar_ids:
            continue
        if view == "personal":
            if not calendar["visible"] and calendar_ids is None:
                continue
        elif not (calendar["scope"] == view and calendar["shared"]):
            continue
        out[calendar["id"]] = calendar
    return out


def _sort_key(item: dict[str, Any]) -> tuple[str, int, str, str]:
    return (item["date"], 0 if item["all_day"] else 1, item.get("start") or "", item["title"])


def occurrences(
    principal: str,
    first: date,
    last: date,
    *,
    calendar_ids: list[str] | None = None,
    view: str = "personal",
    include_planner: bool | None = None,
) -> list[dict[str, Any]]:
    """Every occurrence on the local days ``first``…``last`` (inclusive), soonest first."""
    _require_principal(principal)
    if last < first:
        raise CalendarError("the range ends before it starts")
    if (last - first).days > MAX_RANGE_DAYS:
        raise CalendarError(f"a range is at most {MAX_RANGE_DAYS} days")
    store = _store()
    settings = get_prefs(principal)
    tz = timecalc.zone(settings["timezone_effective"])
    visible = _visible_calendars(principal, view, calendar_ids)
    lo, hi = first - timedelta(days=1), last + timedelta(days=2)
    rows = store.events_in_range(principal, lo.isoformat(), hi.isoformat(), list(visible))

    raw: list[tuple[dict[str, Any], str]] = []
    series_overrides: dict[tuple[str, str], list[dict[str, Any]]] = {}
    exceptions: list[dict[str, Any]] = []
    for row in rows:
        if row["recurrence_id"]:
            exceptions.append(row)  # placed after the series have been expanded
            continue
        if str(row.get("status") or "").upper() == "CANCELLED":
            continue
        overrides: list[dict[str, Any]] = []
        if row.get("rrule") or row.get("rdates"):
            cache_key = (row["calendar_id"], row["uid"])
            if cache_key not in series_overrides:
                series_overrides[cache_key] = store.overrides_of(principal, row["calendar_id"], row["uid"])
            overrides = series_overrides[cache_key]
        for instance, effective in _instances(row, lo, hi, overrides):
            raw.append((effective, instance))

    # An exception moved away from its original day is not met by the expansion above, and
    # one moved before the series began arrives without its master in ``rows``.
    expanded = {occ_key(e["id"], i) for e, i in raw}
    masters = {(r["calendar_id"], r["uid"]): r for r in rows if not r["recurrence_id"]}
    for row in exceptions:
        series = (row["calendar_id"], row["uid"])
        master = masters.get(series) or store.master_of(principal, *series)
        if master is not None and (master.get("rrule") or master.get("rdates")):
            key = occ_key(master["id"], row["recurrence_id"])
            if key in expanded or str(master.get("status") or "").upper() == "CANCELLED":
                continue
            resolved = _resolve(principal, key, visible)  # None: cancelled or excluded
            if resolved is not None:
                raw.append(resolved)
                expanded.add(key)
        elif series not in masters and str(row.get("status") or "").upper() != "CANCELLED":
            raw.append((row, ""))  # an override whose master is gone stands alone

    keys = [occ_key(e["id"], i) for e, i in raw]
    commitments = store.commitments_for(principal, keys)
    seen = set(keys)
    # Occurrences the user moved INTO this range from outside it.
    for moved in store.commitments_moved_into(principal, first.isoformat(), last.isoformat()):
        if moved["occ_key"] in seen:
            continue
        resolved = _resolve(principal, moved["occ_key"], visible)
        if resolved is not None:
            raw.append(resolved)
            commitments[moved["occ_key"]] = moved
            seen.add(moved["occ_key"])

    out: list[dict[str, Any]] = []
    for event, instance in raw:
        calendar = visible.get(event["calendar_id"])
        if calendar is None:
            continue
        item = _present(event, instance, calendar, commitments.get(occ_key(event["id"], instance)), tz)
        if item["end_date"] < first.isoformat() or item["date"] > last.isoformat():
            continue
        if view != "personal" and item["private"]:
            item.update(title="Busy", description="", location="", note="", progress="", blocker="", next_step="")
        out.append(item)

    counts = store.prepared_counts(principal, [o["key"] for o in out])
    for item in out:
        item["prepared"] = counts.get(item["key"], 0)

    if view == "personal" and calendar_ids is None:
        wanted = settings.get("show_planner", True) if include_planner is None else include_planner
        if wanted:
            out.extend(_planner_items(first, last, tz))
    out.sort(key=_sort_key)
    return out


def _resolve(principal: str, key: str, visible: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], str] | None:
    """The (event, instance) behind an occurrence key, or None when it is gone."""
    event_id, compact = split_key(key)
    event = _store().get_event(principal, event_id)
    if event is None or event["calendar_id"] not in visible:
        return None
    if not compact:
        return event, ""
    instance = _instance_from_compact(compact)
    day = date.fromisoformat(instance[:10])
    overrides = _store().overrides_of(principal, event["calendar_id"], event["uid"])
    for found, effective in _instances(event, day - timedelta(days=1), day + timedelta(days=2), overrides):
        if found == instance:
            return effective, instance
    return None


def _planner_items(first: date, last: date, tz: Any) -> list[dict[str, Any]]:
    """The Planner's own appointments, shown read-only so there is one agenda to look at.

    They stay the Planner's: their reminders, edits and completion live there, and this
    module never announces them (one owner per event).
    """
    try:
        from navig.pim import service as planner  # noqa: PLC0415
    except ImportError:
        return []
    try:
        start = datetime.combine(first, datetime.min.time(), tzinfo=tz)
        end = datetime.combine(last + timedelta(days=1), datetime.min.time(), tzinfo=tz)
        # Confirmed appointments only: a proposal the user has not accepted is not a plan.
        rows = planner.agenda(start=start, end=end, include_done=True, proposed=False)
    except Exception:  # noqa: BLE001 - the Planner being unreadable must not empty the calendar
        logger.debug("calendar: planner agenda unavailable", exc_info=True)
        return []
    out = []
    for row in rows or []:
        begin = timecalc.from_utc_iso(row.get("due_at"))
        if begin is None:
            continue
        finish = timecalc.from_utc_iso(row.get("end_at")) or begin
        local_start, local_end = begin.astimezone(tz), finish.astimezone(tz)
        if not first.isoformat() <= local_start.date().isoformat() <= last.isoformat():
            continue
        out.append(
            {
                "key": f"planner:{row.get('id')}", "event_id": str(row.get("id")),
                "calendar_id": PLANNER_CALENDAR, "calendar": "Planner", "color": PALETTE[-1],
                "title": str(row.get("title") or ""), "description": str(row.get("notes") or ""),
                "location": str(row.get("location") or ""), "all_day": False, "transparent": False,
                "private": True, "recurring": False, "source": "planner", "read_only": True,
                "actionable": False, "notify": False,
                "status": "done" if row.get("completed_at") else "planned",
                "progress": "", "blocker": "", "next_step": "", "note": "", "postponed": 0,
                "snoozed_until": None, "revision": 0, "source_rev": 1, "moved_from": None,
                "date": local_start.date().isoformat(), "end_date": local_end.date().isoformat(),
                "start": local_start.isoformat(), "end": local_end.isoformat(),
                "start_utc": timecalc.to_utc_iso(begin), "end_utc": timecalc.to_utc_iso(finish),
                "tz": str(getattr(tz, "key", "UTC")), "prepared": 0,
            }
        )
    return out


def occurrence(principal: str, key: str, *, detail: bool = True) -> dict[str, Any]:
    """One occurrence, with its history, prepared work and recent notifications."""
    _require_principal(principal)
    if str(key).startswith("planner:"):
        raise NotFound("that entry lives in the Planner")
    store = _store()
    visible = _visible_calendars(principal, "personal", [c["id"] for c in store.list_calendars(principal)])
    resolved = _resolve(principal, key, visible)
    if resolved is None:
        raise NotFound("that entry is no longer in the calendar")
    event, instance = resolved
    tz = user_zone(principal)
    item = _present(event, instance, visible[event["calendar_id"]], store.commitment(principal, key), tz)
    if detail:
        item["history"] = store.history(principal, key, 30)
        item["prepared_items"] = store.prepared_for(principal, key)
        item["prepared"] = len(item["prepared_items"])
        item["notifications"] = [
            {
                "id": i["id"], "kind": i["kind"], "state": i["state"], "at": i["created_at"],
                "reason": i["reason"], "evidence": i["evidence"], "outcomes": i["outcomes"],
                "title": i["title"],
            }
            for i in store.intents_touching(principal, key, 10)
        ]
    return item


# ── actions on an occurrence ─────────────────────────────────────────────────


def _move_target(item: dict[str, Any], value: Any, tz: Any, now: datetime) -> str:
    """Where a move lands, in the shape the overlay stores (a day, or a local wall time)."""
    text = str(value or "").strip().lower()
    today = now.astimezone(tz).date()
    if text in ("", "tomorrow"):
        target_day = today + timedelta(days=1)
    elif text == "today":
        target_day = today
    elif text in ("next_week", "next week"):
        target_day = today + timedelta(days=7)
    else:
        try:
            if "t" in text and not item["all_day"]:
                parsed = datetime.fromisoformat(str(value).strip())
                if parsed.tzinfo is not None:
                    parsed = parsed.astimezone(tz).replace(tzinfo=None)
                return parsed.strftime(timecalc.WALL_FMT)
            target_day = date.fromisoformat(text[:10])
        except ValueError as exc:
            raise CalendarError("move to 'tomorrow', 'next week' or a date like 2027-01-06") from exc
    if item["all_day"]:
        return target_day.isoformat()
    current = datetime.fromisoformat(item["start"]).replace(tzinfo=None)
    return datetime.combine(target_day, current.time()).strftime(timecalc.WALL_FMT)


def act(
    principal: str,
    key: str,
    action: str,
    *,
    surface: str,
    value: Any = None,
    expected_revision: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Apply one action to one occurrence and return it as every client now sees it.

    ``expected_revision`` is the revision the caller last read. When it no longer matches,
    nothing is written and :class:`Conflict` carries the current state — the losing side of
    two simultaneous edits is told, not silently overwritten.
    """
    _require_principal(principal)
    if action not in ACTIONS:
        raise CalendarError(f"unknown action: {action}")
    item = occurrence(principal, key, detail=False)
    now = now or _utc_now()
    tz = user_zone(principal)
    fields: dict[str, Any] = {}
    detail: dict[str, Any] = {}
    text = str(value or "").strip()[:2000]

    if action == "done":
        fields = {"status": "done", "snooze_until": None, "blocker": ""}
    elif action == "started":
        fields = {"status": "started", "snooze_until": None}
    elif action == "partial":
        fields = {"status": "partial"}
        if text:
            fields["progress"] = text
    elif action == "blocked":
        fields = {"status": "blocked", "blocker": text}
    elif action == "skip":
        fields = {"status": "skipped", "snooze_until": None}
    elif action == "drop":
        fields = {"status": "dropped", "snooze_until": None}
    elif action == "reopen":
        fields = {"status": "planned", "blocker": ""}
    elif action == "snooze":
        try:
            minutes = int(value) if value not in (None, "") else 30
        except (TypeError, ValueError) as exc:
            raise CalendarError("snooze takes a number of minutes") from exc
        if not 1 <= minutes <= 7 * 24 * 60:
            raise CalendarError("snooze is between 1 minute and 7 days")
        until = now + timedelta(minutes=minutes)
        fields = {"snooze_until": timecalc.to_utc_iso(until)}
        detail = {"minutes": minutes, "until": fields["snooze_until"]}
    elif action == "unsnooze":
        fields = {"snooze_until": None}
    elif action == "move":
        target = _move_target(item, value, tz, now)
        fields = {
            "moved_to": target, "postponed": item["postponed"] + 1, "snooze_until": None,
            "status": "planned" if item["status"] in ("skipped", "dropped") else item["status"],
        }
        detail = {"from": item["date"], "to": target}
    elif action == "unmove":
        fields = {"moved_to": None}
    elif action == "note":
        fields = {"note": text}
    elif action == "progress":
        fields = {"progress": text}
        if item["status"] == "planned" and text:
            fields["status"] = "partial"
    elif action == "next_step":
        fields = {"next_step": text}
    if text and action in ("partial", "blocked", "note", "progress", "next_step"):
        detail["text"] = text[:500]

    written = _store().write_commitment(
        principal, key, item["event_id"], fields,
        surface=surface, action=action, detail=detail, expected_revision=expected_revision,
    )
    if written is None:
        raise Conflict("this entry changed elsewhere", occurrence(principal, key, detail=False))
    if action == "done":
        _remember_what_helped(principal, key, item)
    _emit("occurrence", principal=principal, key=key, action=action, surface=surface)
    return occurrence(principal, key, detail=False)


def _remember_what_helped(principal: str, key: str, item: dict[str, Any]) -> None:
    """An entry finished after the user asked for help with it: note the fact, once.

    Only an observed sequence is recorded (help was asked, then the entry was done) — never
    a guess about why. The note stays on this brain, is listed in Settings, can be erased
    there, and reaches the coach only when the user allows the ``notes`` source.
    """
    store = _store()
    asked = [h for h in store.history(principal, key, 30) if h["action"] == "help"]
    if not asked or any(n["occ_key"] == key for n in store.list_notes(principal, 200)):
        return
    kind = str((asked[0].get("detail") or {}).get("kind") or "steps")
    how = "a short timed step" if kind == "step" else "breaking it into steps"
    store.add_note(principal, "helped", f"Finished after {how}: {item['title'][:120]}", key)


# ── local events ─────────────────────────────────────────────────────────────


def _local_calendar(principal: str, calendar_id: str | None) -> dict[str, Any]:
    store = _store()
    if calendar_id:
        calendar = store.get_calendar(principal, calendar_id)
        if calendar is None:
            raise NotFound("no such calendar")
        if calendar["kind"] != "local":
            raise Forbidden("an imported calendar is read-only — add to a local one")
        return calendar
    for calendar in store.list_calendars(principal):
        if calendar["kind"] == "local":
            return calendar
    with store.tx() as conn:
        new_calendar = store.insert_calendar(
            conn, principal, {"name": "My calendar", "kind": "local", "color": PALETTE[0], "actionable": True}
        )
    return store.get_calendar(principal, new_calendar) or {}


def _saved_length(base: dict[str, Any] | None) -> timedelta | None:
    """The stored entry's own length. An update that names no end keeps it: moving a
    three-hour entry, or resending its start unchanged, must not cut it to an hour."""
    if not base or not base.get("start") or not base.get("end"):
        return None
    try:
        return datetime.fromisoformat(str(base["end"])) - datetime.fromisoformat(str(base["start"]))
    except ValueError:
        return None


def _event_fields(fields: dict[str, Any], tz: Any, base: dict[str, Any] | None = None) -> dict[str, Any]:
    out = dict(base or {})
    title = str(fields.get("title", out.get("title", "")) or "").strip()
    if not title:
        raise CalendarError("a title is required")
    out["title"] = title[:300]
    length = _saved_length(base)
    for key in ("description", "location"):
        if key in fields:
            out[key] = str(fields.get(key) or "")[:20000 if key == "description" else 500]
    if "all_day" in fields or "start" in fields or "end" in fields or base is None:
        all_day = bool(fields.get("all_day", out.get("all_day", False)))
        start_raw = str(fields.get("start") or out.get("start") or "").strip()

        def saved(kind: bool, default: timedelta) -> timedelta:
            """How long the entry already lasts; *default* for a new one or a change of kind."""
            return length if length is not None and bool((base or {}).get("all_day")) is kind else default

        if not start_raw:
            raise CalendarError("a start is required")
        try:
            if all_day:
                start_day = date.fromisoformat(start_raw[:10])
                end_raw = str(fields.get("end") or "").strip()
                end_day = date.fromisoformat(end_raw[:10]) if end_raw else start_day + saved(True, timedelta(days=1))
                if end_day <= start_day:
                    end_day = start_day + timedelta(days=1)
                out.update(all_day=True, start=start_day.isoformat(), end=end_day.isoformat(), tzid="")
            else:
                start = datetime.fromisoformat(start_raw)
                zone_name = str(getattr(tz, "key", "UTC"))
                if not fields.get("start") and out.get("tzid"):
                    # The stored start is on the zone it was written in, not today's.
                    start = start.replace(tzinfo=timecalc.zone(out["tzid"]))
                if start.tzinfo is not None:
                    start = start.astimezone(tz).replace(tzinfo=None)
                end_raw = str(fields.get("end") or "").strip()
                end = datetime.fromisoformat(end_raw) if end_raw else start + saved(False, timedelta(hours=1))
                if end.tzinfo is not None:
                    end = end.astimezone(tz).replace(tzinfo=None)
                if end < start:
                    raise CalendarError("the entry ends before it starts")
                out.update(
                    all_day=False, start=start.strftime(timecalc.WALL_FMT),
                    end=end.strftime(timecalc.WALL_FMT), tzid=zone_name,
                )
        except ValueError as exc:
            raise CalendarError(f"unreadable date or time: {exc}") from exc
    return out


def create_event(principal: str, fields: dict[str, Any], *, idempotency_key: str = "") -> dict[str, Any]:
    """Add an entry to a local calendar. A retried request with the same
    ``idempotency_key`` returns the entry the first one made."""
    _require_principal(principal)
    store = _store()
    if idempotency_key:
        previous = store.kv_get(principal, f"idem:{idempotency_key}")
        if previous and store.get_event(principal, previous):
            return occurrence(principal, previous, detail=False)
    calendar = _local_calendar(principal, fields.get("calendar_id"))
    event = _event_fields(fields, user_zone(principal))
    event.update(uid=f"navig-{new_id()}", klass="PRIVATE", recurrence_id="")
    first_day, last_day = _index_days(event)
    with store.tx() as conn:
        event_id = store.insert_event(
            conn, principal, calendar["id"], event, batch_id="", first_day=first_day, last_day=last_day
        )
    if idempotency_key:
        store.kv_set(principal, f"idem:{idempotency_key}", event_id)
    store.add_history(principal, event_id, "os", "created", {})
    _emit("event", principal=principal, key=event_id)
    return occurrence(principal, event_id, detail=False)


def update_event(principal: str, event_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    _require_principal(principal)
    store = _store()
    event = store.get_event(principal, split_key(event_id)[0])
    if event is None:
        raise NotFound("no such entry")
    calendar = store.get_calendar(principal, event["calendar_id"])
    if calendar is None or calendar["kind"] != "local":
        raise Forbidden("an imported entry is read-only — its status, notes and date can still be changed")
    updated = _event_fields(fields, user_zone(principal), event)
    first_day, last_day = _index_days(updated)
    with store.tx() as conn:
        store.update_event(conn, event["id"], updated, batch_id="", first_day=first_day, last_day=last_day)
    store.mark_prepared_stale(principal, event["id"])
    _emit("event", principal=principal, key=event["id"])
    return occurrence(principal, event["id"], detail=False)


def delete_event(principal: str, event_id: str) -> None:
    _require_principal(principal)
    store = _store()
    event = store.get_event(principal, split_key(event_id)[0])
    if event is None:
        raise NotFound("no such entry")
    calendar = store.get_calendar(principal, event["calendar_id"])
    if calendar is None or calendar["kind"] != "local":
        raise Forbidden("an imported entry is read-only — skip or drop it instead")
    from navig_sdk.store import utcnow  # noqa: PLC0415

    with store.tx() as conn:
        conn.execute("UPDATE events SET removed_at = ? WHERE id = ?", (utcnow(), event["id"]))
    _emit("event", principal=principal, key=event["id"], removed=True)


# ── import: preview → commit → rollback ──────────────────────────────────────


def _purge_previews() -> None:
    now = _time.monotonic()
    for token in [t for t, p in _PREVIEWS.items() if p["expires"] < now]:
        _PREVIEWS.pop(token, None)
    while len(_PREVIEWS) > MAX_PREVIEWS:
        _PREVIEWS.pop(min(_PREVIEWS, key=lambda t: _PREVIEWS[t]["expires"]), None)


def _suggest_target(principal: str, parsed: ParsedCalendar, name: str) -> tuple[dict[str, Any] | None, str, list[dict[str, Any]]]:
    """Which existing calendar this file most plausibly belongs to, and why.

    A renamed copy of a file already imported is recognised by its bytes; a re-export of
    the same calendar by its entries; the same name alone is only offered as a candidate.
    """
    store = _store()
    existing = [c for c in store.list_calendars(principal) if c["kind"] == "snapshot"]
    identical = store.batch_by_fingerprint(principal, parsed.fingerprint)
    if identical:
        calendar = store.get_calendar(principal, identical["calendar_id"])
        if calendar:
            return calendar, "identical_file", []
    uids = {e.uid for e in parsed.events}
    candidates: list[dict[str, Any]] = []
    for calendar in existing:
        have = {e["uid"] for e in store.events_of_calendar(principal, calendar["id"], include_removed=True)}
        overlap = len(uids & have)
        if overlap:
            candidates.append({"id": calendar["id"], "name": calendar["name"], "overlap": overlap})
    candidates.sort(key=lambda c: -c["overlap"])
    if candidates and uids and candidates[0]["overlap"] * 2 >= len(uids):
        return store.get_calendar(principal, candidates[0]["id"]), "same_entries", candidates
    # A calendar that was removed (or whose import was undone) and whose entries these are:
    # bring THAT one back rather than making a twin, so every occurrence keeps its identity
    # and with it the status, notes and moves the user left on it.
    digest = parsed.uid_digest()
    for calendar in store.list_calendars(principal, include_removed=True):
        if calendar["removed_at"] and calendar["kind"] == "snapshot" and uids:
            if calendar["source_uid_digest"] == digest:
                return calendar, "restored", candidates
            have = {e["uid"] for e in store.events_of_calendar(principal, calendar["id"], include_removed=True)}
            if len(uids & have) * 2 >= len(uids):
                return calendar, "restored", candidates
    for calendar in existing:
        if name and calendar["name"].strip().lower() == name.strip().lower():
            candidates.append({"id": calendar["id"], "name": calendar["name"], "overlap": 0})
    return None, "new", candidates


def _diff(principal: str, calendar: dict[str, Any] | None, parsed: ParsedCalendar) -> dict[str, Any]:
    new = updated = unchanged = 0
    plan: list[tuple[str, Any, dict[str, Any] | None]] = []
    removals: list[dict[str, Any]] = []
    if calendar is None:
        return {
            "new": len(parsed.events), "updated": 0, "unchanged": 0,
            "plan": [("insert", e, None) for e in parsed.events], "removals": [],
        }
    existing = {
        (e["uid"], e["recurrence_id"]): e
        for e in _store().events_of_calendar(principal, calendar["id"], include_removed=True)
    }
    incoming = set()
    for event in parsed.events:
        key = (event.uid, event.recurrence_id)
        incoming.add(key)
        current = existing.get(key)
        if current is None:
            new += 1
            plan.append(("insert", event, None))
        elif current["removed_at"] is not None:
            new += 1
            plan.append(("update", event, current))  # a removed row comes back, same id
        elif current["content_hash"] != event.content_hash:
            updated += 1
            plan.append(("update", event, current))
        else:
            unchanged += 1
    for key, current in existing.items():
        if key not in incoming and current["removed_at"] is None:
            removals.append(current)
    return {"new": new, "updated": updated, "unchanged": unchanged, "plan": plan, "removals": removals}


def preview_import(
    principal: str,
    data: bytes | str,
    filename: str = "",
    *,
    calendar_id: str | None = None,
) -> dict[str, Any]:
    """Read a file and say exactly what committing it would do. Writes nothing.

    ``calendar_id`` picks the target: an existing calendar's id, ``"new"`` to force a
    separate calendar, or ``None`` to let the service suggest one.
    """
    _require_principal(principal)
    try:
        parsed = parse_ics(data)
    except SnapshotError as exc:
        raise CalendarError(str(exc)) from exc
    stem = PurePath(str(filename or "")).name
    name = (parsed.name or PurePath(stem).stem or "Calendar").strip()[:80]
    store = _store()

    if calendar_id == "new":
        target, reason, candidates = None, "new", []
    elif calendar_id:
        target = store.get_calendar(principal, calendar_id)
        if target is None:
            raise NotFound("no such calendar")
        if target["kind"] != "snapshot":
            raise Forbidden("a file can only replace a calendar that came from a file")
        reason, candidates = "chosen", []
    else:
        target, reason, candidates = _suggest_target(principal, parsed, name)

    diff = _diff(principal, target, parsed)
    span = parsed.span
    token = new_id("pv_")
    with _PREVIEW_LOCK:
        _purge_previews()
        _PREVIEWS[token] = {
            "principal": principal, "parsed": parsed, "filename": stem, "name": name,
            "target": target["id"] if target else None, "expires": _time.monotonic() + PREVIEW_TTL_S,
        }
    return {
        "token": token,
        "filename": stem,
        "name": name,
        "fingerprint": parsed.fingerprint[:16],
        "counts": {
            "total": len(parsed.events), "new": diff["new"], "updated": diff["updated"],
            "unchanged": diff["unchanged"], "errors": sum(1 for i in parsed.issues if i.code != "truncated"),
            "duplicates": parsed.duplicates_in_file, "to_remove": len(diff["removals"]),
            "all_day": sum(1 for e in parsed.events if e.all_day),
            "timed": sum(1 for e in parsed.events if not e.all_day),
            "recurring": sum(1 for e in parsed.events if e.rrule or e.rdates),
            "private": sum(1 for e in parsed.events if e.klass != "PUBLIC"),
            "transparent": sum(1 for e in parsed.events if e.transparent),
        },
        "span": {"first": span[0], "last": span[1]} if span else None,
        "timezone": parsed.timezone,
        "issues": [i.to_dict() for i in parsed.issues[:50]],
        "issues_total": len(parsed.issues),
        "ignored": parsed.ignored,
        "target": {
            "calendar_id": target["id"] if target else None,
            "name": target["name"] if target else name,
            "reason": reason,
            "actionable": bool(target["actionable"]) if target else None,
        },
        "identical": reason == "identical_file" and not diff["new"] and not diff["updated"],
        "candidates": candidates[:5],
        "removals": [
            {"title": r["title"], "date": str(r["start"])[:10]} for r in diff["removals"][:50]
        ],
        "sample": [
            {"title": e.title, "date": e.start[:10], "all_day": e.all_day}
            for e in sorted(parsed.events, key=lambda e: e.start)[:5]
        ],
        "expires_in": PREVIEW_TTL_S,
    }


def commit_import(
    principal: str,
    token: str,
    *,
    name: str | None = None,
    actionable: bool | None = None,
    notify: bool | None = None,
    remove_missing: bool = False,
) -> dict[str, Any]:
    """Write a previewed file — every row or none. Returns the batch (the undo handle).

    Committing the same token twice returns the first batch: a retried request, a double
    tap or a reconnect does not import the file again.
    """
    _require_principal(principal)
    store = _store()
    done = store.kv_get(principal, f"import:{token}")
    if done:
        batch = store.get_batch(principal, done)
        if batch:
            return _batch_view(batch)
    with _PREVIEW_LOCK:
        _purge_previews()
        preview = _PREVIEWS.get(token)
    if preview is None or preview["principal"] != principal:
        raise NotFound("this preview has expired — open the file again")
    parsed: ParsedCalendar = preview["parsed"]
    target = (
        store.get_calendar(principal, preview["target"], include_removed=True) if preview["target"] else None
    )
    if preview["target"] and target is None:
        raise NotFound("the target calendar was removed — open the file again")
    diff = _diff(principal, target, parsed)
    batch_id = new_id("ib_")
    revived = bool(target and target["removed_at"])
    # Undoing this import must take the calendar away again whether it made it or revived it.
    created_calendar = target is None or revived
    counts = {
        "new": diff["new"], "updated": diff["updated"], "unchanged": diff["unchanged"],
        "removed": len(diff["removals"]) if remove_missing else 0, "total": len(parsed.events),
    }

    with store.tx() as conn:
        if target is None:
            taken = {c["color"] for c in store.list_calendars(principal)}
            color = next((c for c in PALETTE if c not in taken), PALETTE[0])
            calendar_id = store.insert_calendar(
                conn, principal,
                {
                    "name": (name or preview["name"]).strip()[:80] or "Calendar",
                    "kind": "snapshot", "color": color,
                    "actionable": bool(actionable), "notify": notify is not False,
                    "source_name": preview["filename"], "timezone": parsed.timezone
                    if timecalc.is_valid_zone(parsed.timezone or "") else "",
                },
            )
        else:
            calendar_id = target["id"]
            if revived:
                store.revive_calendar(conn, principal, calendar_id)
            patch: dict[str, Any] = {}
            if name:
                patch["name"] = name.strip()[:80]
            if actionable is not None:
                patch["actionable"] = actionable
            if notify is not None:
                patch["notify"] = notify
            if patch:
                store.update_calendar(principal, calendar_id, patch, conn)
        store.update_calendar(
            principal, calendar_id,
            {
                "source_name": preview["filename"], "source_fingerprint": parsed.fingerprint,
                "source_uid_digest": parsed.uid_digest(),
            },
            conn,
        )
        seq = 0
        for op, event, current in diff["plan"]:
            payload = event.to_dict()
            first_day, last_day = _index_days(payload)
            if op == "insert":
                event_id = store.insert_event(
                    conn, principal, calendar_id, payload,
                    batch_id=batch_id, first_day=first_day, last_day=last_day,
                )
                store.insert_batch_op(conn, batch_id, seq, "insert", event_id, None)
            else:
                store.insert_batch_op(conn, batch_id, seq, "update", current["id"], current)
                store.update_event(
                    conn, current["id"], payload,
                    batch_id=batch_id, first_day=first_day, last_day=last_day,
                )
            seq += 1
        if remove_missing:
            from navig_sdk.store import utcnow  # noqa: PLC0415

            for current in diff["removals"]:
                store.insert_batch_op(conn, batch_id, seq, "remove", current["id"], current)
                conn.execute("UPDATE events SET removed_at = ? WHERE id = ?", (utcnow(), current["id"]))
                seq += 1
        store.insert_batch(
            conn,
            {
                "id": batch_id, "principal": principal, "calendar_id": calendar_id,
                "filename": preview["filename"], "fingerprint": parsed.fingerprint,
                "uid_digest": parsed.uid_digest(), "counts": counts,
                "created_calendar": created_calendar,
            },
        )
        conn.execute(
            "INSERT INTO kv (principal, key, value) VALUES (?,?,?) "
            "ON CONFLICT(principal, key) DO UPDATE SET value = excluded.value",
            (principal, f"import:{token}", batch_id),
        )

    with _PREVIEW_LOCK:
        _PREVIEWS.pop(token, None)
    if store.get_prefs(principal) is None:
        store.put_prefs(principal, prefs_mod.with_defaults(None))  # the watcher's work list
    _emit("import", principal=principal, calendar_id=calendar_id, batch_id=batch_id)
    return _batch_view(store.get_batch(principal, batch_id) or {})


def _batch_view(batch: dict[str, Any]) -> dict[str, Any]:
    return {
        "batch_id": batch.get("id"), "calendar_id": batch.get("calendar_id"),
        "filename": batch.get("filename"), "counts": batch.get("counts") or {},
        "created_calendar": bool(batch.get("created_calendar")),
        "committed_at": batch.get("committed_at"), "rolled_back_at": batch.get("rolled_back_at"),
    }


def batches(principal: str, calendar_id: str | None = None) -> list[dict[str, Any]]:
    _require_principal(principal)
    return [_batch_view(b) for b in _store().list_batches(principal, calendar_id)]


def rollback_import(principal: str, batch_id: str) -> dict[str, Any]:
    """Undo ONE import: rows it added go, rows it changed return to what they were, rows it
    removed come back. Nothing imported before or after it is touched."""
    _require_principal(principal)
    store = _store()
    batch = store.get_batch(principal, batch_id)
    if batch is None:
        raise NotFound("no such import")
    if batch["rolled_back_at"]:
        return _batch_view(batch)
    newer = [
        b for b in store.list_batches(principal, batch["calendar_id"], limit=200)
        if not b["rolled_back_at"] and b["committed_at"] > batch["committed_at"]
    ]
    if newer:
        raise Conflict("a newer import of this calendar exists — undo that one first")
    from navig_sdk.store import utcnow  # noqa: PLC0415

    now = utcnow()
    with store.tx() as conn:
        for op in store.batch_ops(batch_id):
            if op["op"] == "insert":
                conn.execute("UPDATE events SET removed_at = ?, updated_at = ? WHERE id = ?", (now, now, op["event_id"]))
            elif op["before"]:
                store.restore_event(conn, op["before"])
        if batch["created_calendar"]:
            store.remove_calendar(conn, principal, batch["calendar_id"])
        conn.execute("UPDATE batches SET rolled_back_at = ? WHERE id = ?", (now, batch_id))
    _emit("import", principal=principal, calendar_id=batch["calendar_id"], batch_id=batch_id, rolled_back=True)
    return _batch_view(store.get_batch(principal, batch_id) or {})


# ── summaries shared by every surface ────────────────────────────────────────


def day(principal: str, when: date, **kwargs: Any) -> list[dict[str, Any]]:
    return occurrences(principal, when, when, **kwargs)


def plan_span(principal: str) -> dict[str, Any]:
    """First and last day any non-repeating entry falls on — where the plan begins and ends."""
    store = _store()
    rows = store._read_all(  # noqa: SLF001 - one aggregate, kept beside its only reader
        "SELECT MIN(first_day) AS lo, MAX(CASE WHEN last_day = ? THEN first_day ELSE last_day END) AS hi, "
        "SUM(CASE WHEN last_day = ? THEN 1 ELSE 0 END) AS open_ended "
        "FROM events WHERE principal = ? AND removed_at IS NULL",
        (OPEN_END, OPEN_END, principal),
    )
    row = rows[0] if rows else None
    return {
        "first": row["lo"] if row else None,
        "last": row["hi"] if row else None,
        "open_ended": bool(row and row["open_ended"]),
    }


def notes(principal: str) -> list[dict[str, Any]]:
    _require_principal(principal)
    return _store().list_notes(principal)


def add_note(principal: str, kind: str, text: str, key: str = "") -> dict[str, Any]:
    _require_principal(principal)
    clean = str(text or "").strip()[:1000]
    if not clean:
        raise CalendarError("a note needs some text")
    note_id = _store().add_note(principal, str(kind or "note")[:24], clean, key)
    return {"id": note_id, "kind": kind, "text": clean, "occ_key": key}


def forget_note(principal: str, note_id: str) -> None:
    _require_principal(principal)
    if not _store().delete_note(principal, note_id):
        raise NotFound("no such note")


def forget_everything(principal: str) -> int:
    """Erase what the coach remembered about what helped. The plan itself is untouched."""
    _require_principal(principal)
    return _store().clear_notes(principal)
