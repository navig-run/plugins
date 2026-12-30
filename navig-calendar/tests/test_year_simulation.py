"""A whole year under a controlled clock.

Two synthetic calendars with the shape of a real annual plan — 121 work entries and 119
personal ones, all-day, private, 19 December 2026 to 31 December 2027 — are imported, and
the watcher is ticked 21 times a day, round the clock, for every one of the 378 local days.
The profile is the one a careful user would set: Europe/Paris, Russian, a 09:00 briefing, a
14:30 conditional check-in, a 20:30 review, quiet from 22:00 to 08:00, at most three
coaching contacts a day, and work coaching paused for a holiday week.

The year is walked in four consecutive stretches (one test each, so no single test is long);
together they cover every day exactly once, which the last test checks.

It is a simulation: the transport is a fake that records what would have left the process,
and the database is in memory. Nothing here proves a real chat received anything.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import pytest
import yearsim
from conftest import LIFE_DAYS, OWNER, WORK_DAYS, import_bytes, year_calendar

from navig_calendar import timecalc, watcher

FIRST, LAST = date(2026, 12, 19), date(2027, 12, 31)
STRETCHES = [
    (date(2026, 12, 19), date(2027, 3, 31)),  # winter, and the spring clock change
    (date(2027, 4, 1), date(2027, 6, 30)),
    (date(2027, 7, 1), date(2027, 9, 30)),  # the holiday week
    (date(2027, 10, 1), date(2027, 12, 31)),  # the autumn clock change, and the plan's end
]


@pytest.fixture
def year(cal, clock, monkeypatch):
    # An in-memory database: the same store, service and watcher, without a few hundred
    # thousand file writes. What survives a restart is proven on real files elsewhere.
    from navig_calendar import store as store_mod

    store_mod.reset_store()
    monkeypatch.setattr(store_mod, "default_db_path", lambda: Path(":memory:"))
    # The brain's host sits in another zone entirely; the user's days must not notice.
    monkeypatch.setattr(timecalc, "system_zone_name", lambda: "Pacific/Auckland")
    delivery = yearsim.TimedDelivery(clock)
    watcher.set_delivery(delivery)
    _, work = import_bytes(cal, year_calendar("work"), "Work-2027.ics", calendar_id="new")
    _, life = import_bytes(cal, year_calendar("life"), "Life-2027.ics", calendar_id="new")
    cal.set_prefs(OWNER, {**yearsim.PROFILE, "pauses": [yearsim.holiday_pause(work["calendar_id"])]})
    return {"cal": cal, "delivery": delivery, "work": work["calendar_id"], "life": life["calendar_id"]}


@pytest.mark.parametrize(("first", "last"), STRETCHES, ids=["winter-spring", "spring", "summer", "autumn-winter"])
async def test_every_day_of_the_year_is_handled_without_duplicates_or_lost_progress(year, clock, first, last):
    cal, delivery = year["cal"], year["delivery"]
    assert len(cal.occurrences(OWNER, FIRST, LAST)) == 240  # the whole plan is in the brain
    window = cal.occurrences(OWNER, first, last)
    # Every entry sits on the day the plan gave it, before anything happens.
    assert Counter(i["date"] for i in window) == Counter(d.isoformat() for d in WORK_DAYS + LIFE_DAYS if first <= d <= last)

    expected = await yearsim.live(cal, clock, first, last, FIRST)
    result = yearsim.check(
        cal, delivery, first, last, window=window, work_calendar_id=year["work"], expected=expected, total=240
    )

    assert result["paused"] == (2 if first <= yearsim.HOLIDAY[0] <= last else 0)  # the holiday's Monday and Tuesday
    assert result["announced"] == result["entries"] - result["paused"]
    assert any(i["kind"] == "weekly" for i in result["intents"])
    if first == FIRST:  # in the user's language, and saying something specific
        opening = result["sent_by_key"]["brief:2026-12-19"]
        assert opening["title"] == "Сегодня, сб, 19 дек"
        assert "В плане на сегодня: 2" in opening["body"] and "Реалистичный первый шаг" in opening["body"]
    for day in yearsim.DST_BRIEFINGS:  # both sides of both clock changes really were exercised
        if first <= date.fromisoformat(day) <= last:
            assert f"brief:{day}" in result["sent_by_key"]

    # A re-import after all of that changes nothing and loses nothing.
    for kind, name in (("work", "Work-2027.ics"), ("life", "Life-2027.ics")):
        preview, _ = import_bytes(cal, year_calendar(kind), name)
        assert preview["identical"] is True
    final = cal.occurrences(OWNER, FIRST, LAST)
    assert len(final) == 240 and len(cal.calendars(OWNER)) == 2
    assert {i["key"]: i["status"] for i in final} == result["statuses"]


def test_the_four_stretches_cover_every_day_of_the_plan_exactly_once():
    days = [first + timedelta(days=n) for first, last in STRETCHES for n in range((last - first).days + 1)]

    assert days == [FIRST + timedelta(days=n) for n in range((LAST - FIRST).days + 1)]
    assert len(days) == 378
    assert len(WORK_DAYS) + len(LIFE_DAYS) == 240
    assert set(WORK_DAYS + LIFE_DAYS) <= set(days)
    assert all(date.fromisoformat(day) in days for day in yearsim.DST_BRIEFINGS)
