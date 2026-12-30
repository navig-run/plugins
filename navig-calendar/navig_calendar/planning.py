"""What is due right now — the one authoritative calculation.

There is no timer per entry and no job per reminder. Once a minute the watcher asks this
module a single question: *given the user's settings, their clock and the state of today's
entries, which logical messages are due at this moment?* The answer is a short list of
:class:`Due` items, each with a stable ``logical_key`` — the watcher claims that key before
it sends, so the same message cannot be produced twice however often the question is asked.

Everything here is a function of its arguments. No clock, no store, no network — which is
what lets a whole year be simulated minute by minute in a test.

The rules, in the order they are applied:

1. ``mode = off`` or a global stop: nothing. A global pause holds everything until its day.
2. Nothing unsolicited inside quiet hours. A message whose time falls in them waits for
   the quiet window to end — and is dropped if that is past its catch-up window.
3. An all-day entry is a plan for the day: it surfaces at the briefing time, never at 00:00.
   A timed entry — including a real midnight meeting — gets a reminder before its start.
4. At most ``daily_cap`` coaching contacts per local day, counted across channels as one
   logical contact each. The weekly summary replaces that day's review instead of adding one.
5. After two optional nudges in a row went unanswered, optional nudges stop until the user
   does anything at all.
6. After downtime there is one catch-up, never a replay.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any

from navig_calendar import prefs as prefs_mod
from navig_calendar import timecalc

__all__ = ["COACHING_KINDS", "DELIVERED_STATES", "Due", "plan"]

#: Kinds that count toward the daily cap. A timed-event reminder and a snooze the user asked
#: for are reminders, not coaching, and do not.
COACHING_KINDS = ("briefing", "checkin", "review", "weekly", "catchup")
#: Optional nudges — the ones silence switches off.
OPTIONAL_KINDS = ("checkin", "review")
#: Intent states that mean "the user got (or may have got) this" — they hold the claim.
DELIVERED_STATES = ("claimed", "recorded", "accepted", "ambiguous", "failed", "muted")
OPEN = ("planned", "started", "partial", "blocked")
DOWNTIME = timedelta(hours=20)
CATCHUP_DAYS = 7
PRE_QUIET_LEAD = timedelta(minutes=10)
#: How long after its start an entry whose reminder is set for the start can still be announced.
START_GRACE = timedelta(minutes=5)
SILENCE_LIMIT = 2


@dataclass(frozen=True)
class Due:
    kind: str
    logical_key: str
    local_date: str
    due_at: datetime  # aware UTC — when it became due
    occ_keys: tuple[str, ...] = ()
    optional: bool = False
    feed_only: bool = False  # recorded in the Feed, not pushed (inside quiet hours)
    reason: str = ""
    evidence: tuple[dict[str, Any], ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)


def _at(local: datetime, clock: time, tz: Any) -> datetime:
    """Today's *clock* on the user's wall, as a UTC moment."""
    return timecalc.to_instant(datetime.combine(local.date(), clock), tz)


def _after_quiet(moment: datetime, tz: Any, quiet: tuple[time, time]) -> datetime:
    """*moment*, or the end of the quiet window it falls in."""
    local = moment.astimezone(tz)
    if not timecalc.in_quiet_hours(local, *quiet):
        return moment
    return timecalc.to_instant(timecalc.quiet_end(local, *quiet), tz)


def _evidence(items: list[dict[str, Any]], limit: int = 5) -> tuple[dict[str, Any], ...]:
    return tuple(
        {"type": "occurrence", "key": i["key"], "status": i["status"], "date": i["date"]}
        for i in items[:limit]
    )


def delivery_held(settings: dict[str, Any], now: datetime, calendar_ids: tuple[str, ...] = ()) -> bool:
    """Whether a push that is already owed must wait at *now*: stopped or paused, inside
    quiet hours, or every calendar it is about is under a dated pause."""
    tz = timecalc.zone(settings.get("timezone_effective") or settings.get("timezone"))
    local = now.astimezone(tz)
    day = local.date()
    if prefs_mod.coaching_paused(settings, day):
        return True
    if timecalc.in_quiet_hours(local, *prefs_mod.quiet_window(settings)):
        return True
    return bool(calendar_ids) and all(prefs_mod.calendar_paused(settings, c, day) for c in calendar_ids)


def coachable(item: dict[str, Any], settings: dict[str, Any], local_day: Any) -> bool:
    """Whether the coach may talk about this entry today."""
    if item.get("source") == "planner" or not item.get("notify"):
        return False
    return not prefs_mod.calendar_paused(settings, item["calendar_id"], local_day)


def plan(
    settings: dict[str, Any],
    now: datetime,
    today: list[dict[str, Any]],
    *,
    claimed_today: list[dict[str, Any]] | None = None,
    upcoming_timed: list[dict[str, Any]] | None = None,
    snoozed: list[dict[str, Any]] | None = None,
    last_tick: datetime | None = None,
    missed: list[dict[str, Any]] | None = None,
    unanswered_optional: int | Callable[[], int] = 0,
    week: list[dict[str, Any]] | None = None,
) -> list[Due]:
    """The messages due at *now*. See the module docstring for the rules.

    ``today`` is the day's occurrences as the service presents them; ``claimed_today`` the
    intents already claimed for this local day; ``upcoming_timed`` the timed occurrences
    starting within the next day; ``snoozed`` the occurrences whose snooze has run out;
    ``missed`` the unfinished actionable entries from days the brain was not running.
    ``unanswered_optional`` is the current silence streak, or a callable that computes it —
    asked only when an optional nudge is otherwise due, which is twice a day at most.
    ``week`` is the last seven local days' occurrences — what the weekly summary is about.
    """
    mode = settings.get("mode") or "off"
    if mode not in prefs_mod.MODES or mode == "off" or settings.get("stopped"):
        return []
    tz = timecalc.zone(settings.get("timezone_effective") or settings.get("timezone"))
    local = now.astimezone(tz)
    day = local.date()
    day_iso = day.isoformat()
    if prefs_mod.coaching_paused(settings, day):
        return []
    quiet = prefs_mod.quiet_window(settings)
    in_quiet = timecalc.in_quiet_hours(local, *quiet)
    catchup = timedelta(hours=int(settings.get("catchup_hours") or 0))
    claimed = {c["logical_key"]: c for c in (claimed_today or [])}
    coaching_sent = sum(
        1 for c in claimed.values() if c["kind"] in COACHING_KINDS and c["state"] in DELIVERED_STATES
    )
    cap = int(settings.get("daily_cap") or 0)
    coach = mode in prefs_mod.COACH_MODES
    out: list[Due] = []

    mine = [i for i in today if coachable(i, settings, day)]
    # A goal is an entry from a calendar the user marked "things I can act on". Anything
    # else — a meeting, a birthday, a Planner appointment — is context: listed, never chased.
    goals = [i for i in mine if i.get("actionable")]
    open_goals = [i for i in goals if i["status"] in OPEN]
    fixed = [
        i for i in today
        if i["status"] in OPEN and not i.get("actionable")
        and (i.get("source") == "planner" or coachable(i, settings, day))
    ]

    def window(due: datetime) -> bool:
        """Due, not in quiet hours, and still useful."""
        return due <= now <= due + catchup and not in_quiet

    def budget() -> bool:
        return coaching_sent + sum(1 for d in out if d.kind in COACHING_KINDS) < cap

    # ── timed reminders: before a real start time, midnight included ──────────
    lead = timedelta(minutes=int(settings.get("event_lead_minutes") or 0))
    for item in upcoming_timed or []:
        if item["status"] not in OPEN or not coachable(item, settings, day):
            continue
        start = timecalc.from_utc_iso(item.get("start_utc"))
        # A reminder set for the start itself is due when the start has already arrived, so it
        # needs a moment after it; one set earlier is useless by then.
        until = start if start is None or lead else start + START_GRACE
        if start is None or until <= now:
            continue
        due = start - lead
        feed_only = False
        tonight = False
        if timecalc.in_quiet_hours(due.astimezone(tz), *quiet):
            # A reminder that would ring in quiet hours is given before they begin instead.
            local_start = start.astimezone(tz)
            evening = datetime.combine(local_start.date(), quiet[0])
            if evening > local_start.replace(tzinfo=None):
                evening -= timedelta(days=1)
            early = timecalc.to_instant(evening, tz) - PRE_QUIET_LEAD
            if now <= early + timedelta(hours=1) and early < start:
                due, tonight = early, True
            else:
                feed_only = True
        if due <= now < until:
            out.append(
                Due(
                    "event_soon", f"soon:{item['key']}:{item['start_utc']}", day_iso, due,
                    (item["key"],), feed_only=feed_only or in_quiet,
                    reason=(
                        f"Starts at {start.astimezone(tz):%H:%M}; reminders are set "
                        + (f"{int(lead.total_seconds() // 60)} minutes ahead." if lead else "for the start.")
                    ),
                    evidence=_evidence([item]), extra={"tonight": tonight},
                )
            )

    # ── a snooze the user asked for ───────────────────────────────────────────
    if not in_quiet:
        for item in snoozed or []:
            if item["status"] not in OPEN or not coachable(item, settings, day):
                continue
            out.append(
                Due(
                    "snooze", f"snz:{item['key']}:{item['snoozed_until']}", day_iso, now, (item["key"],),
                    reason="You asked to be reminded at this time.", evidence=_evidence([item]),
                )
            )

    # ── the morning briefing (carries a catch-up line after downtime) ─────────
    was_down = last_tick is not None and now - last_tick >= DOWNTIME
    missed = [m for m in (missed or []) if m["status"] in OPEN] if was_down else []
    briefing_due = _after_quiet(_at(local, timecalc.parse_clock(settings.get("briefing_time"), "09:00"), tz), tz, quiet)
    briefing_key = f"brief:{day_iso}"
    briefing_possible = bool(open_goals or fixed)
    if briefing_possible and briefing_key not in claimed and window(briefing_due) and budget():
        late = now - briefing_due > timedelta(minutes=45)
        out.append(
            Due(
                "briefing", briefing_key, day_iso, briefing_due,
                tuple(i["key"] for i in open_goals + fixed),
                reason=(
                    f"Daily briefing time ({settings.get('briefing_time')}). "
                    f"{len(open_goals)} planned and {len(fixed)} fixed today."
                    + (" Sent late: the brain was not running at the usual time." if late else "")
                ),
                evidence=_evidence(open_goals + fixed),
                extra={"late": late, "missed": [m["key"] for m in missed]},
            )
        )
    elif missed and not briefing_possible and f"catchup:{day_iso}" not in claimed and not in_quiet and budget():
        out.append(
            Due(
                "catchup", f"catchup:{day_iso}", day_iso, now, tuple(m["key"] for m in missed[:20]),
                reason=f"The brain was not running since {last_tick.astimezone(tz):%d %b %H:%M}; {len(missed)} planned entries passed.",
                evidence=_evidence(missed), extra={"missed": [m["key"] for m in missed]},
            )
        )

    if not coach:
        return out
    streak: list[int] = []

    def silenced() -> bool:
        if not streak:
            streak.append(int(unanswered_optional() if callable(unanswered_optional) else unanswered_optional))
        return streak[0] >= SILENCE_LIMIT

    # ── the conditional check-in: only when something is still untouched ──────
    untouched = [i for i in open_goals if i["status"] == "planned" and not i.get("snoozed_until")]
    check_due = _after_quiet(_at(local, timecalc.parse_clock(settings.get("checkin_time"), "14:30"), tz), tz, quiet)
    if (
        settings.get("checkin_enabled") and untouched
        and f"check:{day_iso}" not in claimed and window(check_due) and budget() and not silenced()
    ):
        focus = sorted(untouched, key=lambda i: (-int(i.get("postponed") or 0), i["title"]))[0]
        out.append(
            Due(
                "checkin", f"check:{day_iso}", day_iso, check_due, (focus["key"],), optional=True,
                reason=f"{len(untouched)} of today's entries have no progress recorded by {settings.get('checkin_time')}.",
                evidence=_evidence([focus] + [i for i in untouched if i is not focus]),
            )
        )

    # ── the evening review, or the weekly summary in its place ────────────────
    review_due = _after_quiet(_at(local, timecalc.parse_clock(settings.get("review_time"), "20:30"), tz), tz, quiet)
    weekly_day = settings.get("weekly_enabled") and day.weekday() == int(settings.get("weekly_day", 6))
    if weekly_day:
        # The week, not the day: seven local days of goals, and nothing to say when the
        # week had none (a Sunday with no entry of its own can still close a busy week).
        week_goals = [i for i in (week or []) if i.get("actionable") and coachable(i, settings, day)]
        iso_year, iso_week, _ = day.isocalendar()
        key = f"weekly:{iso_year}-W{iso_week:02d}"
        if week_goals and key not in claimed and window(review_due) and budget():
            out.append(
                Due(
                    "weekly", key, day_iso, review_due, tuple(i["key"] for i in week_goals),
                    reason=(
                        f"Weekly summary day; it replaces today's review ({settings.get('review_time')}). "
                        f"{len(week_goals)} entries were planned in the last seven days."
                    ),
                    evidence=_evidence(week_goals),
                )
            )
    elif (
        settings.get("review_enabled") and goals
        and f"review:{day_iso}" not in claimed and window(review_due) and budget() and not silenced()
    ):
        out.append(
            Due(
                "review", f"review:{day_iso}", day_iso, review_due, tuple(i["key"] for i in goals), optional=True,
                reason=f"Evening review time ({settings.get('review_time')}); {len(goals)} entries were planned today.",
                evidence=_evidence(goals),
            )
        )
    return out
