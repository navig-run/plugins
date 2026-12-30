"""The year walk shared by the synthetic simulation and the private acceptance run.

One function ticks the watcher through a stretch of local days with a user who answers on
two days in three; another checks everything that must hold afterwards. Both take the plan
as data, so the same checks run over generated calendars and over real files.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from conftest import OWNER, FakeDelivery

from navig_calendar import planning, timecalc, watcher
from navig_calendar.store import get_store

PARIS = ZoneInfo("Europe/Paris")
QUIET = (time(22, 0), time(8, 0))
HOLIDAY = (date(2027, 8, 24), date(2027, 8, 30))
#: Round the clock: through the night, and just before, at and just after every time a
#: message is set for or could leak at — including both edges of quiet hours.
TICKS = [
    time(0, 0), time(3, 0), time(6, 0), time(7, 30), time(8, 0), time(8, 30), time(9, 0), time(9, 30),
    time(10, 0), time(12, 0), time(14, 0), time(14, 30), time(15, 0), time(18, 0), time(20, 0),
    time(20, 30), time(21, 0), time(21, 30), time(22, 0), time(22, 30), time(23, 30),
]
#: The UTC hour a 09:00 Paris briefing leaves at, either side of each clock change.
DST_BRIEFINGS = {"2027-03-27": 8, "2027-03-28": 7, "2027-10-30": 7, "2027-10-31": 8}

PROFILE = {
    "mode": "coach", "telegram": True, "language": "ru", "timezone": "Europe/Paris",
    "show_planner": False, "briefing_time": "09:00", "checkin_time": "14:30",
    "review_time": "20:30", "quiet_start": "22:00", "quiet_end": "08:00", "daily_cap": 3,
}


class TimedDelivery(FakeDelivery):
    """Also remembers WHEN each message left, on the user's own clock."""

    def __init__(self, clock) -> None:
        super().__init__()
        self.clock = clock

    async def telegram(self, principal, message, intent, settings):
        outcome = await super().telegram(principal, message, intent, settings)
        self.telegram_sent[-1]["local"] = self.clock.now.astimezone(PARIS)
        self.telegram_sent[-1]["utc"] = self.clock.now.astimezone(timezone.utc)
        return outcome


def holiday_pause(work_calendar_id: str) -> dict:
    return {"calendar_id": work_calendar_id, "from": HOLIDAY[0].isoformat(), "to": HOLIDAY[1].isoformat(), "label": "отпуск"}


async def live(cal, clock, first: date, last: date, origin: date) -> dict[str, str]:
    """Tick through every day of the stretch. Returns the statuses the user set."""
    expected: dict[str, str] = {}
    day = first
    while day <= last:
        index = (day - origin).days
        for moment in TICKS:
            clock.set(timecalc.to_instant(datetime.combine(day, moment), PARIS))
            await watcher.tick(clock.now)
            if moment == time(10, 0) and index % 3 == 0:  # everything planned today gets done, in the OS
                for item in cal.day(OWNER, day):
                    cal.act(OWNER, item["key"], "done", surface="os")
                    expected[item["key"]] = "done"
            if moment == time(15, 0) and index % 3 == 1:  # one thing is started, from Telegram
                for item in cal.day(OWNER, day)[:1]:
                    cal.act(OWNER, item["key"], "started", surface="telegram")
                    expected[item["key"]] = "started"
        day += timedelta(days=1)
    return expected


def check(cal, delivery: TimedDelivery, first: date, last: date, *, window: list[dict], work_calendar_id: str,
          expected: dict[str, str], total: int) -> dict:
    """Everything that must be true after living through ``first``…``last``.

    ``window`` is the stretch's occurrences as read BEFORE the walk (the plan as imported).
    Returns a few counts for the caller to report.
    """
    by_key = {i["key"]: i for i in window}
    in_window = lambda d: first <= d <= last  # noqa: E731
    intents = [dict(row) for row in get_store()._read_all("SELECT * FROM intents WHERE principal = ? ORDER BY created_at", (OWNER,))]
    for intent in intents:
        intent["occ_keys"] = json.loads(intent["occ_keys"])
    briefings = [i for i in intents if i["kind"] == "briefing"]

    # ── every entry reached its own day's briefing, exactly once ──────────────
    announced: Counter[str] = Counter()
    for briefing in briefings:
        for key in briefing["occ_keys"]:
            announced[key] += 1
            assert by_key[key]["date"] == briefing["local_date"], "an entry was announced on a day that is not its own"
    paused = {
        k for k, i in by_key.items()
        if i["calendar_id"] == work_calendar_id and HOLIDAY[0].isoformat() <= i["date"] <= HOLIDAY[1].isoformat()
    }
    assert set(announced) == set(by_key) - paused
    assert set(announced.values()) == {1}
    for key in paused:  # held back from the nudging, never lost from the plan
        assert cal.occurrence(OWNER, key, detail=False)["date"] == by_key[key]["date"]

    # ── the agenda itself: every entry still on its intended local date ───────
    planned_days = Counter(i["date"] for i in window)
    assert all(i["all_day"] and i["start"] is None for i in window)

    # ── nothing was ever sent in quiet hours ──────────────────────────────────
    sent = delivery.telegram_sent
    assert sent, "the simulation produced no messages at all"
    assert [m for m in sent if timecalc.in_quiet_hours(m["local"], *QUIET)] == []
    assert min(m["local"].time() for m in sent) == time(9, 0)
    assert max(m["local"].time() for m in sent) == time(20, 30)

    # ── no duplicates, anywhere ───────────────────────────────────────────────
    assert len({m["logical_key"] for m in sent}) == len(sent)
    assert len({i["logical_key"] for i in intents}) == len(intents)
    delivered = [i for i in intents if i["state"] == "accepted"]
    assert len(delivered) == len(sent)
    assert len(delivery.feed_rows) == len(delivered)  # one Feed row per logical message
    assert delivery.feed_calls == len(delivered)  # and each was written exactly once

    # ── at most three coaching contacts per local day, on every single day ────
    per_day: dict[str, list[str]] = defaultdict(list)
    for intent in delivered:
        if intent["kind"] in planning.COACHING_KINDS:
            per_day[intent["local_date"]].append(intent["kind"])
    assert max(len(v) for v in per_day.values()) <= 3
    # Silence on a day with no plan. The one exception is the weekly summary, which closes a
    # WEEK: it may fall on a Sunday with no entry of its own, never on an empty week.
    for day_iso, kinds_sent in per_day.items():
        if day_iso in planned_days:
            continue
        assert kinds_sent == ["weekly"], (day_iso, kinds_sent)
        sunday = date.fromisoformat(day_iso)
        assert sunday.weekday() == 6
        assert any((sunday - timedelta(days=n)).isoformat() in planned_days for n in range(7))
    paused_days = {by_key[k]["date"] for k in paused}
    other_days = {i["date"] for k, i in by_key.items() if k not in paused}
    assert not (set(per_day) & (paused_days - other_days))  # no work nudges during the holiday

    # ── 09:00 on the user's wall clock, whatever UTC is doing that day ────────
    sent_by_key = {m["logical_key"]: m for m in sent}
    for briefing in briefings:
        if briefing["logical_key"] in sent_by_key:
            assert sent_by_key[briefing["logical_key"]]["local"].time() == time(9, 0)
    for day, utc_hour in DST_BRIEFINGS.items():
        if in_window(date.fromisoformat(day)) and day in planned_days:
            assert sent_by_key[f"brief:{day}"]["utc"].hour == utc_hour, day

    # ── the weekly summary replaces the Sunday review instead of adding to it ─
    assert all(date.fromisoformat(i["local_date"]).weekday() != 6 for i in intents if i["kind"] == "review")

    # ── no progress was lost ──────────────────────────────────────────────────
    plan_first = date.fromisoformat(min(i["date"] for i in window)) - timedelta(days=400)
    after = {i["key"]: i["status"] for i in cal.occurrences(OWNER, plan_first, plan_first + timedelta(days=799))}
    assert len(after) == total
    assert {k: after[k] for k in expected} == expected
    assert Counter(after.values())["planned"] == total - len(expected)
    return {
        "entries": len(window), "announced": len(announced), "paused": len(paused), "messages": len(sent),
        "feed_rows": len(delivery.feed_rows), "sent_by_key": sent_by_key, "intents": intents, "statuses": after,
        "max_per_day": max(len(v) for v in per_day.values()),
    }
