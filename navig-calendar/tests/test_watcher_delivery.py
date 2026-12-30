"""The watcher: what is sent, when, how many times — and what is never sent.

Every delivery here goes through a fake transport. Nothing in this file proves that a real
Telegram chat received anything; it proves the decisions, the claims and the bookkeeping.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from conftest import OWNER, calendar_text, import_bytes, vevent

from navig_calendar import watcher
from navig_calendar.store import get_store

PARIS = ZoneInfo("Europe/Paris")
DAY = date(2027, 1, 4)  # a Monday


def at(hour: int, minute: int = 0, day: date = DAY) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=PARIS)


def goal(uid: str, title: str, day: date = DAY, description: str = "Open a clean profile. Repeat with the key.") -> list[str]:
    return vevent(uid, title, start=day.strftime("%Y%m%d"), end=(day + timedelta(days=1)).strftime("%Y%m%d"), description=description)


async def run(clock, moment: datetime) -> list[dict]:
    clock.set(moment)
    return await watcher.tick(clock.now)


def kinds(delivery) -> list[str]:
    return [m["kind"] for m in delivery.telegram_sent]


@pytest.fixture
def coach(cal, delivery):
    cal.set_prefs(OWNER, {"mode": "coach", "telegram": True, "language": "en"})
    import_bytes(cal, calendar_text("Work", [goal("a@x", "Check both logins")]), "w.ics")
    return cal


# ── the vertical slice ───────────────────────────────────────────────────────


async def test_an_all_day_goal_surfaces_at_the_briefing_time_once(coach, delivery, clock):
    assert await run(clock, at(0, 0)) == []  # not at midnight
    assert await run(clock, at(8, 59)) == []
    sent = await run(clock, at(9, 0))
    await run(clock, at(9, 1))
    await run(clock, at(9, 30))

    assert [s["kind"] for s in sent] == ["briefing"]
    assert sent[0]["state"] == "accepted"
    assert sent[0]["outcomes"] == {"feed": {"state": "recorded"}, "telegram": {"state": "accepted"}}
    assert len(delivery.feed_rows) == 1 and kinds(delivery) == ["briefing"]
    assert "Check both logins" in delivery.telegram_sent[0]["body"]
    assert "Open a clean profile." in delivery.telegram_sent[0]["body"]  # one achievable first move


async def test_snooze_in_telegram_then_done_in_os_stops_every_follow_up(coach, delivery, clock):
    await run(clock, at(9, 0))
    key = coach.day(OWNER, DAY)[0]["key"]

    coach.act(OWNER, key, "snooze", surface="telegram", value=30)
    assert coach.occurrence(OWNER, key, detail=False)["snoozed_until"] == "2027-01-04T08:30:00Z"  # 09:30 Paris
    assert await run(clock, at(9, 29)) == []
    reminded = await run(clock, at(9, 30))
    assert [r["kind"] for r in reminded] == ["snooze"]
    assert coach.occurrence(OWNER, key, detail=False)["snoozed_until"] is None

    coach.act(OWNER, key, "done", surface="os")
    for moment in (at(14, 30), at(20, 30), at(21, 0)):
        await run(clock, moment)

    # The check-in is gone (nothing is untouched); the review still reports the day.
    assert kinds(delivery) == ["briefing", "snooze", "review"]
    assert "Done: 1" in delivery.telegram_sent[-1]["body"]


async def test_a_restart_and_a_reimport_send_nothing_twice(coach, delivery, clock):
    from navig_calendar import store

    await run(clock, at(9, 0))
    store.reset_store()  # the brain restarted
    import_bytes(coach, calendar_text("Work", [goal("a@x", "Check both logins")]), "w.ics")
    await run(clock, at(9, 5))
    await run(clock, at(9, 40))

    assert kinds(delivery) == ["briefing"]
    assert len(coach.day(OWNER, DAY)) == 1


# ── delivery outcomes ────────────────────────────────────────────────────────


async def test_two_workers_at_the_same_moment_send_one_message(coach, delivery, clock):
    clock.set(at(9, 0))

    await asyncio.gather(watcher.tick(clock.now), watcher.tick(clock.now), watcher.tick(clock.now))

    assert kinds(delivery) == ["briefing"]
    assert len(delivery.feed_rows) == 1


async def test_a_refused_telegram_send_is_retried_with_backoff_and_the_feed_row_is_not_repeated(coach, delivery, clock):
    delivery.telegram_script = ["failed", "failed"]

    first = await run(clock, at(9, 0))
    assert first[0]["state"] == "failed" and kinds(delivery) == []
    assert await run(clock, at(9, 1)) == []  # too soon
    second = await run(clock, at(9, 2))
    assert second[0]["state"] == "failed"
    assert await run(clock, at(9, 11)) == []  # the second wait is longer
    third = await run(clock, at(9, 12))

    assert third[0]["state"] == "accepted" and kinds(delivery) == ["briefing"]
    assert len(delivery.feed_rows) == 1 and delivery.feed_calls == 1


async def test_retries_stop_after_the_last_backoff_and_never_spill_into_the_next_day(coach, delivery, clock):
    delivery.telegram_script = ["failed"] * 10

    for moment in (at(9, 0), at(9, 2), at(9, 12), at(9, 42), at(10, 30), at(12, 0)):
        await run(clock, moment)
    intent = get_store().intent_by_key(OWNER, "brief:2027-01-04")

    assert intent["attempts"] == 4  # the send and three retries
    assert intent["state"] == "recorded"  # it is in the Feed; Telegram gave up, honestly
    await run(clock, at(9, 0, DAY + timedelta(days=1)))
    assert kinds(delivery) == []  # yesterday's briefing is not resurrected today


@pytest.mark.parametrize("restriction", ["quiet", "paused_until", "dated_pause"])
async def test_a_retry_waits_while_delivery_is_restricted(coach, delivery, clock, restriction):
    delivery.telegram_script = ["failed"]
    await run(clock, at(9, 0))
    hold, lift = {
        "quiet": ({"quiet_start": "09:01", "quiet_end": "10:00"}, {}),
        "paused_until": ({"paused_until": "2027-01-04"}, {"paused_until": ""}),
        "dated_pause": ({"pauses": [{"from": "2027-01-04", "to": "2027-01-04"}]}, {"pauses": []}),
    }[restriction]
    coach.set_prefs(OWNER, hold)

    assert await run(clock, at(9, 2)) == []
    assert kinds(delivery) == []
    coach.set_prefs(OWNER, lift)
    sent = await run(clock, at(10, 0))

    assert [s["state"] for s in sent] == ["accepted"] and kinds(delivery) == ["briefing"]
    assert sent[0]["attempts"] == 2  # waiting is not an attempt


async def test_an_unknown_outcome_is_never_retried(coach, delivery, clock):
    delivery.telegram_script = ["raise"]

    sent = await run(clock, at(9, 0))
    for moment in (at(9, 2), at(9, 12), at(9, 42)):
        await run(clock, moment)

    assert sent[0]["state"] == "ambiguous"
    assert sent[0]["outcomes"]["telegram"]["state"] == "ambiguous"
    assert kinds(delivery) == [] and len(delivery.feed_rows) == 1  # no blind second attempt


async def test_a_claim_interrupted_before_the_send_is_recorded_not_resent(coach, delivery, clock):
    clock.set(at(9, 0))
    store = get_store()
    # The process died after claiming and before any outcome was written.
    store.claim_intent(
        OWNER,
        {"kind": "briefing", "logical_key": "brief:2027-01-04", "local_date": "2027-01-04",
         "due_at": "2027-01-04T08:00:00Z", "title": "Today, Mon 4 Jan", "body": "Planned today: 1"},
    )
    store._write("UPDATE intents SET created_at = ?", ("2027-01-04T07:50:00.000000Z",))

    touched = await run(clock, at(9, 0))

    assert [t["state"] for t in touched] == ["ambiguous"]
    assert kinds(delivery) == []  # Telegram may already have it: not sent again
    assert len(delivery.feed_rows) == 1  # but it is on record in the Feed, once
    await run(clock, at(9, 10))
    assert kinds(delivery) == [] and len(delivery.feed_rows) == 1


async def test_telegram_is_only_used_when_the_user_switched_it_on(coach, delivery, clock):
    coach.set_prefs(OWNER, {"telegram": False})

    sent = await run(clock, at(9, 0))

    assert sent[0]["state"] == "recorded"
    assert sent[0]["outcomes"]["telegram"]["state"] == "off"
    assert kinds(delivery) == [] and len(delivery.feed_rows) == 1


async def test_the_notification_matrix_can_mute_telegram_for_the_type(coach, delivery, clock):
    delivery.telegram_allowed = False

    sent = await run(clock, at(9, 0))

    assert sent[0]["outcomes"]["telegram"] == {"state": "muted", "detail": "switched off in notification settings"}
    assert kinds(delivery) == []


async def test_with_no_running_brain_nothing_is_delivered_and_it_says_so(coach, clock):
    watcher.set_delivery(None)

    sent = await run(clock, at(9, 0))

    assert sent[0]["state"] == "failed"
    assert sent[0]["outcomes"]["feed"] == {"state": "not_configured", "detail": "no running brain"}


# ── timing rules ─────────────────────────────────────────────────────────────


async def test_nothing_is_sent_in_quiet_hours_and_a_time_inside_them_waits_for_their_end(coach, delivery, clock):
    coach.set_prefs(OWNER, {"briefing_time": "07:00"})

    for moment in (at(0, 0), at(3, 0), at(7, 0), at(7, 59)):
        assert await run(clock, moment) == []
    sent = await run(clock, at(8, 0))

    assert [s["kind"] for s in sent] == ["briefing"]
    for moment in (at(22, 0), at(23, 30)):
        assert await run(clock, moment) == []


async def test_a_briefing_missed_by_more_than_the_catch_up_window_is_dropped(coach, delivery, clock):
    # The brain comes up at 16:00; the 09:00 briefing is 7 h old and the window is 6 h.
    await run(clock, at(16, 0))

    assert "briefing" not in kinds(delivery)
    assert get_store().intent_by_key(OWNER, "brief:2027-01-04") is None


async def test_a_briefing_inside_the_window_is_sent_late_and_says_it_is_late(coach, delivery, clock):
    sent = await run(clock, at(11, 30))

    assert sent[0]["kind"] == "briefing"
    assert delivery.telegram_sent[0]["title"].startswith("Catching up")
    assert "Sent late" in sent[0]["reason"]


async def test_a_missed_week_gets_one_catch_up_never_a_replay(cal, delivery, clock):
    cal.set_prefs(OWNER, {"mode": "coach", "telegram": True})
    days = [DAY + timedelta(days=n) for n in range(0, 12)]
    import_bytes(cal, calendar_text("Work", [goal(f"g{n}@x", f"Goal {n}", d) for n, d in enumerate(days)]), "w.ics")
    await run(clock, at(9, 0))  # day 0: normal
    delivery.telegram_sent.clear()
    delivery.feed_rows.clear()

    back = DAY + timedelta(days=9)  # nine days of downtime
    await run(clock, at(10, 0, back))
    for hour in (11, 12, 13):
        await run(clock, at(hour, 0, back))

    assert kinds(delivery) == ["briefing"]  # ONE message, not nine
    body = delivery.telegram_sent[0]["body"]
    assert "While I was offline, 7 planned entries passed" in body  # the last seven days only
    assert "nothing was moved" in body
    assert len(delivery.feed_rows) == 1
    missed_day = cal.day(OWNER, DAY + timedelta(days=4))[0]
    assert missed_day["status"] == "planned" and missed_day["date"] == "2027-01-08"  # no automatic rollover


async def test_at_most_the_daily_cap_of_coaching_contacts(coach, delivery, clock):
    coach.set_prefs(OWNER, {"daily_cap": 2})

    for moment in (at(9, 0), at(14, 30), at(20, 30), at(21, 0)):
        await run(clock, moment)

    assert kinds(delivery) == ["briefing", "checkin"]  # the review would have been a third


async def test_reminders_mode_sends_the_briefing_and_no_coaching(coach, delivery, clock):
    coach.set_prefs(OWNER, {"mode": "reminders"})

    for moment in (at(9, 0), at(14, 30), at(20, 30)):
        await run(clock, moment)

    assert kinds(delivery) == ["briefing"]


async def test_off_stop_and_pause_send_nothing_and_resume_works(coach, delivery, clock):
    coach.set_prefs(OWNER, {"mode": "off"})
    await run(clock, at(9, 0))
    coach.set_prefs(OWNER, {"mode": "coach", "stopped": True})
    await run(clock, at(9, 5))
    coach.set_prefs(OWNER, {"stopped": False, "paused_until": "2027-01-04"})
    await run(clock, at(9, 10))
    assert kinds(delivery) == [] and delivery.feed_rows == {}

    coach.set_prefs(OWNER, {"paused_until": ""})
    await run(clock, at(9, 15))
    assert kinds(delivery) == ["briefing"]


async def test_a_paused_calendar_keeps_its_entries_and_loses_its_nudges(cal, delivery, clock):
    cal.set_prefs(OWNER, {"mode": "coach", "telegram": True})
    _, work = import_bytes(cal, calendar_text("Work", [goal("w@x", "Work goal")]), "w.ics", calendar_id="new")
    import_bytes(cal, calendar_text("Life", [goal("l@x", "Life goal")]), "l.ics", calendar_id="new")
    cal.set_prefs(OWNER, {"pauses": [{"calendar_id": work["calendar_id"], "from": "2027-01-04", "to": "2027-01-10", "label": "holiday"}]})

    await run(clock, at(9, 0))

    body = delivery.telegram_sent[0]["body"]
    assert "Life goal" in body and "Work goal" not in body
    assert {i["title"] for i in cal.day(OWNER, DAY)} == {"Work goal", "Life goal"}  # still in the agenda


async def test_two_unanswered_optional_nudges_pause_optional_nudges_until_the_user_does_anything(cal, delivery, clock):
    cal.set_prefs(OWNER, {"mode": "coach", "telegram": True, "weekly_enabled": False})
    days = [DAY + timedelta(days=n) for n in range(0, 4)]
    import_bytes(cal, calendar_text("Work", [goal(f"g{n}@x", f"Goal {n}", d) for n, d in enumerate(days)]), "w.ics")

    for day in days[:3]:
        for moment in (at(9, 0, day), at(14, 30, day), at(20, 30, day)):
            await run(clock, moment)
    optional = [k for k in kinds(delivery) if k in ("checkin", "review")]
    assert optional == ["checkin", "review"]  # day one only; then silence was respected
    assert kinds(delivery).count("briefing") == 3  # the digest the user opted into continues

    cal.act(OWNER, cal.day(OWNER, days[2])[0]["key"], "started", surface="telegram")
    for moment in (at(9, 0, days[3]), at(14, 30, days[3]), at(20, 30, days[3])):
        await run(clock, moment)
    assert [k for k in kinds(delivery) if k in ("checkin", "review")][2:] == ["checkin", "review"]


async def test_the_weekly_summary_replaces_the_review_it_does_not_add_a_ping(cal, delivery, clock):
    sunday = date(2027, 1, 10)
    cal.set_prefs(OWNER, {"mode": "coach", "telegram": True})
    import_bytes(cal, calendar_text("Life", [goal("s@x", "Long walk", sunday)]), "l.ics")

    for moment in (at(9, 0, sunday), at(14, 30, sunday), at(20, 30, sunday), at(21, 0, sunday)):
        await run(clock, moment)

    assert kinds(delivery) == ["briefing", "checkin", "weekly"]
    assert "One change for next week" in delivery.telegram_sent[-1]["body"]


async def test_the_weekly_summary_covers_the_week_and_stays_silent_after_an_empty_one(cal, delivery, clock):
    sunday = date(2027, 1, 10)  # nothing is planned on the Sunday itself
    cal.set_prefs(OWNER, {"mode": "coach", "telegram": True})
    import_bytes(cal, calendar_text("Work", [goal("t@x", "Tuesday goal", date(2027, 1, 5)), goal("f@x", "Friday goal", date(2027, 1, 8))]), "w.ics")
    cal.act(OWNER, cal.day(OWNER, date(2027, 1, 5))[0]["key"], "done", surface="os")

    await run(clock, at(20, 30, sunday))
    await run(clock, at(20, 30, sunday + timedelta(days=7)))  # the following week had no goals at all

    assert kinds(delivery) == ["weekly"]
    body = delivery.telegram_sent[0]["body"]
    assert "Done: 1" in body and "Tuesday goal" in body
    assert "No word yet: 1" in body and "Friday goal" in body  # silence is "unknown", not "failed"


async def test_removing_the_last_calendar_stops_everything(coach, delivery, clock):
    coach.remove_calendar(OWNER, coach.calendars(OWNER)[0]["id"])

    for moment in (at(9, 0), at(14, 30), at(20, 30)):
        assert await run(clock, moment) == []
    assert delivery.feed_rows == {}


async def test_after_the_plan_ends_nothing_more_is_sent(coach, delivery, clock):
    for day in (DAY + timedelta(days=1), DAY + timedelta(days=30), DAY + timedelta(days=400)):
        for moment in (at(9, 0, day), at(14, 30, day), at(20, 30, day)):
            assert await run(clock, moment) == []
    assert coach.plan_span(OWNER) == {"first": "2027-01-04", "last": "2027-01-04", "open_ended": False}


# ── timed entries ────────────────────────────────────────────────────────────


async def test_a_timed_entry_is_reminded_before_its_start(cal, delivery, clock):
    cal.set_prefs(OWNER, {"mode": "reminders", "telegram": True})
    meeting = vevent("m@x", "Design review", start="20270104T150000", end="20270104T160000", all_day=False, tzid="Europe/Paris")
    import_bytes(cal, calendar_text("Work", [meeting]), "w.ics", actionable=False)

    assert [k for k in [s["kind"] for s in await run(clock, at(14, 29))] if k == "event_soon"] == []
    sent = await run(clock, at(14, 30))
    await run(clock, at(14, 45))

    assert [s["kind"] for s in sent] == ["event_soon"]
    assert delivery.telegram_sent[-1]["title"] == "At 15:00: Design review"
    assert kinds(delivery).count("event_soon") == 1


async def test_a_reminder_set_for_the_start_fires_once_when_the_entry_begins(cal, delivery, clock):
    cal.set_prefs(OWNER, {"mode": "reminders", "telegram": True, "event_lead_minutes": 0})
    meeting = vevent("m@x", "Design review", start="20270104T150000", end="20270104T160000", all_day=False, tzid="Europe/Paris")
    import_bytes(cal, calendar_text("Work", [meeting]), "w.ics", actionable=False)

    await run(clock, at(14, 59))
    assert "event_soon" not in kinds(delivery)
    for moment in (at(15, 0), at(15, 1), at(15, 4), at(15, 30)):
        await run(clock, moment)
    assert kinds(delivery).count("event_soon") == 1


async def test_a_reminder_set_for_the_start_is_not_sent_long_after_it(cal, delivery, clock):
    cal.set_prefs(OWNER, {"mode": "reminders", "telegram": True, "event_lead_minutes": 0})
    meeting = vevent("m@x", "Design review", start="20270104T150000", end="20270104T160000", all_day=False, tzid="Europe/Paris")
    import_bytes(cal, calendar_text("Work", [meeting]), "w.ics", actionable=False)

    await run(clock, at(15, 6))
    assert "event_soon" not in kinds(delivery)


async def test_a_real_midnight_meeting_is_announced_before_quiet_hours_not_during_them(cal, delivery, clock):
    cal.set_prefs(OWNER, {"mode": "reminders", "telegram": True})
    midnight = vevent("d@x", "Deploy window", start="20270105T000000", end="20270105T003000", all_day=False, tzid="Europe/Paris")
    import_bytes(cal, calendar_text("Work", [midnight]), "w.ics", actionable=False)

    await run(clock, at(21, 49))
    assert "event_soon" not in kinds(delivery)
    await run(clock, at(21, 50))
    for moment in (at(22, 30), at(23, 30), at(23, 59)):
        await run(clock, moment)

    assert kinds(delivery).count("event_soon") == 1
    assert delivery.telegram_sent[-1]["title"] == "Tomorrow at 00:00: Deploy window"
    assert cal.day(OWNER, date(2027, 1, 5))[0]["start"] == "2027-01-05T00:00:00+01:00"  # the meeting itself is intact


async def test_a_pre_quiet_reminder_first_seen_after_quiet_began_is_feed_only(cal, delivery, clock):
    cal.set_prefs(OWNER, {"mode": "reminders", "telegram": True})
    midnight = vevent("d@x", "Deploy window", start="20270105T000000", end="20270105T003000", all_day=False, tzid="Europe/Paris")
    import_bytes(cal, calendar_text("Work", [midnight]), "w.ics", actionable=False)

    sent = await run(clock, at(22, 10))  # the 21:50 reminder was missed; quiet hours began at 22:00

    assert [s["kind"] for s in sent] == ["event_soon"]
    assert sent[0]["outcomes"]["telegram"] == {"state": "muted", "detail": "quiet hours"}
    assert kinds(delivery) == [] and len(delivery.feed_rows) == 1


async def test_a_planner_appointment_is_shown_but_never_announced_here(cal, delivery, clock, monkeypatch):
    """One owner per event: the Planner reminds about its own appointments."""
    from navig_calendar import agenda

    planner_row = {
        "key": "planner:7", "event_id": "7", "calendar_id": "planner", "calendar": "Planner", "color": "",
        "title": "Dentist", "description": "", "location": "", "all_day": False, "transparent": False,
        "private": True, "recurring": False, "source": "planner", "read_only": True, "actionable": False,
        "notify": False, "status": "planned", "progress": "", "blocker": "", "next_step": "", "note": "",
        "postponed": 0, "snoozed_until": None, "revision": 0, "source_rev": 1, "moved_from": None,
        "date": "2027-01-04", "end_date": "2027-01-04", "start": "2027-01-04T15:00:00+01:00",
        "end": "2027-01-04T15:30:00+01:00", "start_utc": "2027-01-04T14:00:00Z", "end_utc": "2027-01-04T14:30:00Z",
        "tz": "Europe/Paris", "prepared": 0,
    }
    monkeypatch.setattr(agenda, "_planner_items", lambda first, last, tz: [planner_row] if first <= DAY <= last else [])
    cal.set_prefs(OWNER, {"mode": "coach", "telegram": True, "show_planner": True})
    import_bytes(cal, calendar_text("Work", [goal("a@x", "Check both logins")]), "w.ics")

    for moment in (at(9, 0), at(14, 30), at(14, 31), at(14, 45)):
        await run(clock, moment)

    assert "event_soon" not in kinds(delivery)
    assert "15:00 Dentist" in delivery.telegram_sent[0]["body"]  # listed as fixed context in the briefing


# ── inspection ───────────────────────────────────────────────────────────────


async def test_a_dry_run_composes_everything_and_sends_or_claims_nothing(coach, delivery, clock):
    clock.set(at(8, 0))

    preview = watcher.dry_run(OWNER, at(9, 0))
    upcoming = watcher.next_delivery(OWNER, at(8, 0))

    assert [p["kind"] for p in preview] == ["briefing"]
    assert preview[0]["at_local"] == "2027-01-04T09:00:00+01:00" and preview[0]["telegram"] is True
    assert upcoming["kind"] == "briefing"
    assert delivery.feed_rows == {} and kinds(delivery) == []
    assert get_store().intent_by_key(OWNER, "brief:2027-01-04") is None


async def test_every_message_carries_a_short_factual_reason(coach, delivery, clock):
    await run(clock, at(9, 0))
    await run(clock, at(14, 30))

    briefing, checkin = get_store().recent_intents(OWNER, 5)[::-1]
    assert briefing["reason"] == "Daily briefing time (09:00). 1 planned and 0 fixed today."
    assert checkin["reason"] == "1 of today's entries have no progress recorded by 14:30."
    assert checkin["evidence"][0]["type"] == "occurrence"
