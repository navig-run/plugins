"""Read an ICS file as a SNAPSHOT — what it says, without acting on any of it.

``navig_calendar.ics`` reads a *live* feed and answers "what is coming up". This module is
the other operation: take one file's bytes and report exactly what they contain, so an
import can be previewed, deduplicated and re-run. It is pure — no clock, no network, no
store — and works without navig.

What it keeps that the live provider loses:

* **Date-only values stay dates.** ``DTSTART;VALUE=DATE:20270104`` is an all-day entry on
  4 January, not a meeting at 00:00. The distinction is taken from the property's VALUE
  at the parser boundary and carried as ``all_day``; nothing downstream has to guess it
  back from a midnight timestamp (a real midnight meeting is a different thing).
* **Wall-clock time and zone are stored apart.** A timed value is kept as the wall clock
  it was written in plus its TZID (``""`` = floating). The instant is computed later, in
  one place, so a daylight-saving change is handled once.
* **``DTEND`` stays exclusive**, as the file wrote it.

What it refuses to do: ``VALARM``, ``ATTACH`` and anything else that asks for an action is
counted and dropped — an imported file never gets to schedule a notification, open a link
or run anything. Text is data.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

__all__ = [
    "CalendarTooLarge",
    "Limits",
    "ParseIssue",
    "ParsedCalendar",
    "ParsedEvent",
    "SnapshotError",
    "parse_ics",
]

DATE_FMT = "%Y-%m-%d"
WALL_FMT = "%Y-%m-%dT%H:%M:%S"

#: Frequencies a personal calendar has no use for and whose expansion is unbounded in
#: practice. They are reported, never silently collapsed into one occurrence.
_UNSUPPORTED_FREQ = ("SECONDLY", "MINUTELY", "HOURLY")


class SnapshotError(ValueError):
    """The bytes are not a calendar this reader can import. The message is safe to show."""


class CalendarTooLarge(SnapshotError):
    """The file exceeds a size or count limit — refused before any parsing work."""


@dataclass(frozen=True)
class Limits:
    max_bytes: int = 5 * 1024 * 1024
    max_events: int = 20_000
    max_title: int = 300
    max_description: int = 20_000


@dataclass(frozen=True)
class ParsedEvent:
    uid: str
    recurrence_id: str  # "" for a master / single event, else the instance it overrides
    all_day: bool
    start: str  # all-day: YYYY-MM-DD · timed: YYYY-MM-DDTHH:MM:SS wall clock in `tzid`
    end: str  # exclusive, same shape as `start`; "" = no end given (a moment)
    tzid: str  # IANA zone, "UTC", or "" for a floating (viewer-local) time
    title: str
    description: str
    location: str
    klass: str  # PUBLIC | PRIVATE | CONFIDENTIAL
    transparent: bool  # TRANSP:TRANSPARENT — does not block availability; still a plan
    status: str  # "" | CANCELLED | TENTATIVE | CONFIRMED
    rrule: str
    rdates: tuple[str, ...]
    exdates: tuple[str, ...]
    sequence: int
    source_stamp: str
    content_hash: str

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["rdates"] = list(self.rdates)
        out["exdates"] = list(self.exdates)
        return out


@dataclass(frozen=True)
class ParseIssue:
    index: int  # 1-based position of the VEVENT in the file
    uid: str
    title: str
    code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ParsedCalendar:
    name: str
    prodid: str
    timezone: str  # X-WR-TIMEZONE when the file declares one
    fingerprint: str  # sha256 of the raw bytes — an identical file, whatever its name
    events: list[ParsedEvent] = field(default_factory=list)
    issues: list[ParseIssue] = field(default_factory=list)
    ignored: dict[str, int] = field(default_factory=dict)
    duplicates_in_file: int = 0

    @property
    def span(self) -> tuple[str, str] | None:
        """First and last day any entry touches (inclusive), or None for an empty file."""
        days = sorted(e.start[:10] for e in self.events)
        if not days:
            return None
        last = max(_last_day(e) for e in self.events)
        return days[0], last

    def uid_digest(self) -> str:
        """A digest of the UID set — recognises the same calendar re-exported or renamed."""
        joined = "\n".join(sorted({e.uid for e in self.events}))
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def _last_day(event: ParsedEvent) -> str:
    if not event.end:
        return event.start[:10]
    if event.all_day:
        return (date.fromisoformat(event.end) - timedelta(days=1)).isoformat()
    return event.end[:10]


def _zone_name(tzinfo: Any, tzid_param: str) -> str | None:
    """The IANA name behind a tzinfo, or None when it is a custom/unknown definition."""
    if tzinfo is None:
        return ""
    if tzinfo is timezone.utc or tzinfo.utcoffset(None) == timedelta(0) and str(tzinfo) in ("UTC", "Z"):
        return "UTC"
    for candidate in (getattr(tzinfo, "key", None), getattr(tzinfo, "zone", None), tzid_param):
        if candidate and _is_iana(str(candidate)):
            return str(candidate)
    return None


def _is_iana(name: str) -> bool:
    if name in ("UTC", "Etc/UTC", "GMT"):
        return True
    try:
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        ZoneInfo(name)
    except Exception:  # noqa: BLE001 - any failure means "not a zone we can compute with"
        return False
    return True


def _moment(prop: Any) -> tuple[bool, str, str, str | None]:
    """(all_day, value, tzid, problem) for a DTSTART/DTEND/RECURRENCE-ID property."""
    value = prop.dt
    params = getattr(prop, "params", {}) or {}
    tzid_param = str(params.get("TZID", "") or "")
    if isinstance(value, datetime):
        zone = _zone_name(value.tzinfo, tzid_param)
        if zone is None:
            # A VTIMEZONE this machine has no rules for: keep the exact instant (as UTC)
            # and say so. The moment is right; a recurrence across a DST change may not be.
            utc = value.astimezone(timezone.utc)
            return False, utc.strftime(WALL_FMT), "UTC", f"unknown timezone {tzid_param or value.tzname()!r}"
        return False, value.replace(tzinfo=None).strftime(WALL_FMT), zone, None
    if isinstance(value, date):
        return True, value.strftime(DATE_FMT), "", None
    raise SnapshotError(f"unreadable date value: {value!r}")


def _moments(component: Any, name: str, tzid: str) -> tuple[str, ...]:
    """Every value of a multi-valued date property (RDATE / EXDATE), on the wall clock of
    the series' zone ``tzid`` (a floating series or value is taken as written)."""
    raw = component.get(name)
    if raw is None:
        return ()
    out: list[str] = []
    for prop in raw if isinstance(raw, list) else [raw]:
        for item in getattr(prop, "dts", []) or []:
            value = item.dt
            if isinstance(value, datetime):
                if tzid and value.tzinfo is not None:
                    from zoneinfo import ZoneInfo  # noqa: PLC0415

                    value = value.astimezone(ZoneInfo(tzid))
                out.append(value.replace(tzinfo=None).strftime(WALL_FMT))
            elif isinstance(value, date):
                out.append(value.strftime(DATE_FMT))
    return tuple(sorted(set(out)))


def _text(component: Any, name: str, limit: int) -> tuple[str, bool]:
    raw = component.get(name)
    if raw is None:
        return "", False
    text = str(raw).replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > limit:
        return text[: limit - 1].rstrip() + "…", True
    return text, False


def _rrule_text(component: Any) -> str:
    raw = component.get("rrule")
    if raw is None:
        return ""
    if isinstance(raw, list):  # several RRULE lines: not a shape we expand
        return "\n".join(r.to_ical().decode("utf-8") for r in raw)
    return raw.to_ical().decode("utf-8")


def _check_rrule(rrule: str, all_day: bool, start: str) -> str | None:
    """Why this rule cannot be expanded safely, or None when it can."""
    if "\n" in rrule:
        return "more than one RRULE on a single event"
    upper = rrule.upper()
    freq = re.search(r"FREQ=([A-Z]+)", upper)
    if not freq:
        return "RRULE has no FREQ"
    if freq.group(1) in _UNSUPPORTED_FREQ:
        return f"FREQ={freq.group(1)} (sub-daily repetition) is not supported"
    if "RSCALE=" in upper:
        return "non-Gregorian RSCALE is not supported"
    try:
        from navig_calendar.recurrence import build_rule  # noqa: PLC0415

        build_rule(rrule, all_day=all_day, start=start)
    except Exception as exc:  # noqa: BLE001 - whatever the rule library rejects, we report
        return f"unreadable RRULE: {exc}"
    return None


def _hash(fields: dict[str, Any]) -> str:
    blob = "\x1f".join(f"{k}={fields[k]}" for k in sorted(fields))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def parse_ics(data: bytes | str, *, limits: Limits | None = None) -> ParsedCalendar:
    """Parse one ICS file. Raises :class:`SnapshotError` when the whole file is unusable;
    a problem with a single entry becomes a :class:`ParseIssue` and that entry is left out.
    """
    limits = limits or Limits()
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    if len(raw) > limits.max_bytes:
        raise CalendarTooLarge(
            f"the file is {len(raw) // 1024} KB; the limit is {limits.max_bytes // 1024} KB"
        )
    if raw.startswith(b"\xef\xbb\xbf"):
        raw_text = raw[3:]
    else:
        raw_text = raw
    try:
        text = raw_text.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SnapshotError("the file is not UTF-8 text") from exc
    if "BEGIN:VCALENDAR" not in text.upper():
        raise SnapshotError("this is not an iCalendar file (no BEGIN:VCALENDAR)")
    declared = len(re.findall(r"(?im)^BEGIN:VEVENT\s*$", text))
    if declared > limits.max_events:
        raise CalendarTooLarge(f"the file holds {declared} entries; the limit is {limits.max_events}")

    try:
        from icalendar import Calendar  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - declared dependency
        raise SnapshotError("reading ICS needs the icalendar package") from exc
    try:
        cal = Calendar.from_ical(text)
    except Exception as exc:  # noqa: BLE001 - one message for every malformed-file shape
        raise SnapshotError(f"the file could not be read as iCalendar: {exc}") from exc

    parsed = ParsedCalendar(
        name=str(cal.get("x-wr-calname", "") or "").strip(),
        prodid=str(cal.get("prodid", "") or "").strip(),
        timezone=str(cal.get("x-wr-timezone", "") or "").strip(),
        fingerprint=hashlib.sha256(raw).hexdigest(),
    )
    ignored = {"alarms": 0, "attachments": 0, "todos": 0, "journals": 0}
    seen: set[tuple[str, str]] = set()
    series_zones = _series_zones(cal)
    index = 0

    for component in cal.walk():
        kind = component.name
        if kind == "VALARM":
            ignored["alarms"] += 1
            continue
        if kind == "VTODO":
            ignored["todos"] += 1
            continue
        if kind == "VJOURNAL":
            ignored["journals"] += 1
            continue
        if kind != "VEVENT":
            continue
        index += 1
        uid = str(component.get("uid", "") or "").strip()
        title, title_cut = _text(component, "summary", limits.max_title)
        title = re.sub(r"\s+", " ", title)

        def issue(code: str, detail: str, _uid: str = uid, _title: str = title, _i: int = index) -> None:
            parsed.issues.append(ParseIssue(_i, _uid, _title, code, detail))

        attach = component.get("attach")
        if attach is not None:
            ignored["attachments"] += len(attach) if isinstance(attach, list) else 1

        start_prop = component.get("dtstart")
        if start_prop is None:
            issue("no_start", "the entry has no DTSTART")
            continue
        if isinstance(start_prop, list):
            issue("bad_start", "the entry has more than one DTSTART")
            continue
        try:
            all_day, start, tzid, problem = _moment(start_prop)
        except Exception as exc:  # noqa: BLE001
            issue("bad_start", f"unreadable DTSTART: {exc}")
            continue
        if problem:
            issue("timezone", problem + " — stored as an exact UTC moment")

        end = ""
        end_prop = component.get("dtend")
        duration = component.get("duration")
        try:
            if end_prop is not None and not isinstance(end_prop, list):
                end_all_day, end, end_tz, _ = _moment(end_prop)
                if end_all_day != all_day:
                    issue("bad_end", "DTEND and DTSTART disagree on date vs date-time; end ignored")
                    end = ""
                elif not all_day and end_tz != tzid:
                    end = _rezone(end, end_tz, tzid)
            elif duration is not None:
                delta = duration.dt
                if all_day:
                    days = max(1, delta.days)
                    end = (date.fromisoformat(start) + timedelta(days=days)).isoformat()
                else:
                    end = (datetime.strptime(start, WALL_FMT) + delta).strftime(WALL_FMT)
        except Exception as exc:  # noqa: BLE001
            issue("bad_end", f"unreadable end: {exc}; end ignored")
            end = ""
        if all_day and not end:
            end = (date.fromisoformat(start) + timedelta(days=1)).isoformat()
        if end and end < start or (all_day and end == start):
            issue("bad_end", "the entry ends before it starts; treated as a single day/moment")
            end = (date.fromisoformat(start) + timedelta(days=1)).isoformat() if all_day else ""

        recurrence_id = ""
        rid_prop = component.get("recurrence-id")
        if rid_prop is not None and not isinstance(rid_prop, list):
            try:
                _rid_all_day, rid, rid_tz, _ = _moment(rid_prop)
                # It names an instance by the SERIES' clock. The exception itself may have been
                # moved to another zone, and its own clock would name an instance that is not there.
                recurrence_id = rid if _rid_all_day else _rezone(rid, rid_tz, series_zones.get(uid, tzid))
            except Exception as exc:  # noqa: BLE001
                issue("bad_recurrence_id", f"unreadable RECURRENCE-ID: {exc}")
                continue

        if not uid:
            # No UID means no stable identity: derive one from the content so a re-import
            # of the same file still lands on the same row.
            uid = "navig-nouid-" + _hash({"s": start, "t": title, "e": end})
            issue("no_uid", "the entry has no UID; a stable one was derived from its content", uid)

        rrule = _rrule_text(component)
        if rrule:
            why = _check_rrule(rrule, all_day, start)
            if why:
                issue("unsupported_recurrence", why + " — the series was NOT imported")
                continue

        description, desc_cut = _text(component, "description", limits.max_description)
        location, _ = _text(component, "location", 500)
        if title_cut or desc_cut:
            issue("truncated", "very long text was shortened")
        klass = str(component.get("class", "PUBLIC") or "PUBLIC").strip().upper()
        if klass not in ("PUBLIC", "PRIVATE", "CONFIDENTIAL"):
            klass = "PRIVATE"  # an unknown class is treated as the stricter reading
        transparent = str(component.get("transp", "OPAQUE") or "").strip().upper() == "TRANSPARENT"
        status = str(component.get("status", "") or "").strip().upper()
        try:
            sequence = int(str(component.get("sequence", 0) or 0))
        except ValueError:
            sequence = 0
        stamp = component.get("last-modified") or component.get("dtstamp")
        source_stamp = ""
        if stamp is not None and not isinstance(stamp, list):
            try:
                source_stamp = stamp.dt.strftime("%Y%m%dT%H%M%SZ")
            except Exception:  # noqa: BLE001 - a bad stamp is not worth losing the entry
                source_stamp = ""

        rdates = _moments(component, "rdate", tzid)
        exdates = _moments(component, "exdate", tzid)
        key = (uid, recurrence_id)
        if key in seen:
            parsed.duplicates_in_file += 1
            issue("duplicate", "the same UID appears twice in this file; the first one is kept")
            continue
        seen.add(key)

        content = {
            "all_day": all_day, "start": start, "end": end, "tzid": tzid, "title": title,
            "description": description, "location": location, "klass": klass,
            "transparent": transparent, "status": status, "rrule": rrule,
            "rdates": ",".join(rdates), "exdates": ",".join(exdates),
        }
        parsed.events.append(
            ParsedEvent(
                uid=uid, recurrence_id=recurrence_id, all_day=all_day, start=start, end=end,
                tzid=tzid, title=title or "Untitled", description=description, location=location,
                klass=klass, transparent=transparent, status=status, rrule=rrule, rdates=rdates,
                exdates=exdates, sequence=sequence, source_stamp=source_stamp,
                content_hash=_hash(content),
            )
        )

    parsed.ignored = {k: v for k, v in ignored.items() if v}
    return parsed


def _series_zones(cal: Any) -> dict[str, str]:
    """UID → the zone its repeating entry is written in (exceptions may precede it in the file)."""
    zones: dict[str, str] = {}
    for component in cal.walk("VEVENT"):
        uid = str(component.get("uid", "") or "").strip()
        if not uid or uid in zones or component.get("recurrence-id") is not None:
            continue
        try:
            zones[uid] = _moment(component.get("dtstart"))[2]
        except Exception:  # noqa: BLE001 - an unreadable start is reported when the entry is read
            continue
    return zones


def _rezone(wall: str, from_tz: str, to_tz: str) -> str:
    """A wall-clock string moved from one zone to another (floating passes through)."""
    if not from_tz or not to_tz or from_tz == to_tz:
        return wall
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    moment = datetime.strptime(wall, WALL_FMT).replace(tzinfo=ZoneInfo(from_tz))
    return moment.astimezone(ZoneInfo(to_tz)).replace(tzinfo=None).strftime(WALL_FMT)
