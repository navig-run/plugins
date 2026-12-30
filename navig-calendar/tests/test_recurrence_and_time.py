"""Bounded recurrence expansion, and the one place a calendar value becomes a moment."""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

import pytest

from navig_calendar import timecalc
from navig_calendar.recurrence import RecurrenceError, build_rule, expand

PARIS = ZoneInfo("Europe/Paris")


def _weekly(**over):
    event = {
        "all_day": False, "start": "2027-03-01T09:00:00", "end": "2027-03-01T10:00:00",
        "tzid": "Europe/Paris", "rrule": "FREQ=WEEKLY", "rdates": [], "exdates": [],
    }
    event.update(over)
    return event


def test_a_weekly_meeting_keeps_its_wall_clock_across_both_dst_changes():
    spring = expand(_weekly(), date(2027, 3, 15), date(2027, 4, 5))
    autumn = expand(_weekly(start="2027-10-04T09:00:00", end="2027-10-04T10:00:00"), date(2027, 10, 18), date(2027, 11, 8))

    assert [i["start"] for i in spring] == ["2027-03-15T09:00:00", "2027-03-22T09:00:00", "2027-03-29T09:00:00"]
    assert [i["start"] for i in autumn] == ["2027-10-18T09:00:00", "2027-10-25T09:00:00", "2027-11-01T09:00:00"]
    # …and those wall clocks are different instants either side of the change.
    before = timecalc.to_instant(datetime(2027, 3, 22, 9), PARIS)
    after = timecalc.to_instant(datetime(2027, 3, 29, 9), PARIS)
    assert (before.hour, after.hour) == (8, 7)


def test_an_unbounded_rule_costs_only_the_window_asked_for():
    daily = _weekly(rrule="FREQ=DAILY", start="2020-01-01T09:00:00", end="2020-01-01T09:30:00")

    week = expand(daily, date(2027, 6, 1), date(2027, 6, 8))
    capped = expand(daily, date(2020, 1, 1), date(2030, 1, 1), limit=50)

    assert len(week) == 7
    assert len(capped) == 50  # never past the limit, however wide the window


def test_an_annual_all_day_series_yields_one_instance_per_year_not_one_total():
    birthday = {"all_day": True, "start": "2020-05-17", "end": "2020-05-18", "tzid": "", "rrule": "FREQ=YEARLY", "rdates": [], "exdates": []}

    found = expand(birthday, date(2026, 1, 1), date(2029, 1, 1))

    assert [i["instance"] for i in found] == ["2026-05-17", "2027-05-17", "2028-05-17"]
    assert found[0]["end"] == "2026-05-18"


def test_exdates_remove_instances_and_rdates_add_them():
    event = _weekly(rrule="FREQ=WEEKLY;COUNT=4", exdates=["2027-03-08T09:00:00"], rdates=["2027-03-10T14:00:00"])

    found = [i["instance"] for i in expand(event, date(2027, 3, 1), date(2027, 4, 1))]

    assert found == ["2027-03-01T09:00:00", "2027-03-10T14:00:00", "2027-03-15T09:00:00", "2027-03-22T09:00:00"]


def test_a_utc_until_is_read_on_the_series_own_wall_clock():
    # 08:00Z on 15 March is 09:00 in Paris: the 15 March instance is the last, inclusive.
    event = _weekly(rrule="FREQ=WEEKLY;UNTIL=20270315T080000Z")

    found = [i["instance"] for i in expand(event, date(2027, 3, 1), date(2027, 5, 1))]

    assert found == ["2027-03-01T09:00:00", "2027-03-08T09:00:00", "2027-03-15T09:00:00"]


def test_a_non_repeating_entry_is_its_own_single_instance():
    single = {"all_day": True, "start": "2027-01-04", "end": "2027-01-05", "tzid": "", "rrule": "", "rdates": [], "exdates": []}

    assert expand(single, date(2027, 1, 1), date(2027, 2, 1)) == [{"instance": "2027-01-04", "start": "2027-01-04", "end": "2027-01-05"}]
    assert expand(single, date(2027, 2, 1), date(2027, 3, 1)) == []


def test_a_rule_the_library_rejects_raises_instead_of_guessing():
    with pytest.raises(RecurrenceError):
        build_rule("FREQ=NEVER", all_day=False, start="2027-01-04T09:00:00")


# ── time ─────────────────────────────────────────────────────────────────────


def test_the_spring_gap_resolves_one_hour_later_once():
    # 02:30 on 28 March 2027 does not exist in Paris.
    instant = timecalc.to_instant(datetime(2027, 3, 28, 2, 30), PARIS)

    assert instant == datetime(2027, 3, 28, 1, 30, tzinfo=timezone.utc)
    assert timecalc.wall_at(instant, PARIS) == datetime(2027, 3, 28, 3, 30)


def test_the_autumn_fold_resolves_to_the_first_occurrence():
    # 02:30 on 31 October 2027 happens twice in Paris; the first one is +02:00.
    instant = timecalc.to_instant(datetime(2027, 10, 31, 2, 30), PARIS)

    assert instant == datetime(2027, 10, 31, 0, 30, tzinfo=timezone.utc)


def test_dst_days_are_23_and_25_hours_long():
    spring = timecalc.day_bounds(date(2027, 3, 28), PARIS)
    autumn = timecalc.day_bounds(date(2027, 10, 31), PARIS)

    assert (spring[1] - spring[0]).total_seconds() == 23 * 3600
    assert (autumn[1] - autumn[0]).total_seconds() == 25 * 3600


def test_quiet_hours_wrap_midnight():
    quiet = (time(22, 0), time(8, 0))

    assert timecalc.in_quiet_hours(datetime(2027, 1, 4, 23, 0), *quiet)
    assert timecalc.in_quiet_hours(datetime(2027, 1, 4, 7, 59), *quiet)
    assert not timecalc.in_quiet_hours(datetime(2027, 1, 4, 8, 0), *quiet)
    assert not timecalc.in_quiet_hours(datetime(2027, 1, 4, 21, 59), *quiet)
    assert timecalc.quiet_end(datetime(2027, 1, 4, 23, 0), *quiet) == datetime(2027, 1, 5, 8, 0)


def test_an_unknown_zone_is_utc_rather_than_a_crash():
    assert timecalc.zone("Mars/Olympus") is timezone.utc
    assert not timecalc.is_valid_zone("Mars/Olympus")
    assert timecalc.parse_clock("not a time", "09:00") == time(9, 0)
