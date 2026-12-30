"""Timers and alarms: lifecycle, persistence, limits and corrupt state."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta

import pytest

from navig_voice import paths
from navig_voice.alarms import AlarmStore, PastTime, next_occurrence, on_day
from navig_voice.store import StateError
from navig_voice.timers import KEEP_FINISHED, MAX_ACTIVE_TIMERS, TimerStore


# ── timers ────────────────────────────────────────────────────────────────


def test_timer_set_and_list(state_dir, clock):
    store = TimerStore(clock=clock)
    timer = store.set(300, "tea")
    assert timer.seconds == 300
    assert timer.remaining(clock()) == 300
    listed = store.list()
    assert [item.id for item in listed] == [timer.id]
    assert paths.timers_path().exists()


def test_timer_survives_a_new_store_instance(state_dir, clock):
    TimerStore(clock=clock).set(60, "coffee")
    reopened = TimerStore(clock=clock)
    timers = reopened.list()
    assert len(timers) == 1
    assert timers[0].label == "coffee"


def test_timer_persists_to_the_config_dir(state_dir, clock):
    TimerStore(clock=clock).set(120, "brew")
    payload = json.loads(paths.timers_path().read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert payload["timers"][0]["label"] == "brew"


def test_timer_rejects_bad_durations(state_dir, clock):
    store = TimerStore(clock=clock)
    with pytest.raises(ValueError):
        store.set(0)
    with pytest.raises(ValueError):
        store.set(-5)
    with pytest.raises(ValueError):
        store.set(8 * 24 * 3600)


def test_timer_cancel_by_label(state_dir, clock):
    store = TimerStore(clock=clock)
    first = store.set(300, "tea")
    second = store.set(300, "coffee")
    cancelled = store.cancel("tea")
    assert [timer.id for timer in cancelled] == [first.id]
    assert [timer.id for timer in store.list()] == [second.id]


def test_timer_cancel_all(state_dir, clock):
    store = TimerStore(clock=clock)
    store.set(300, "tea")
    store.set(300, "coffee")
    assert len(store.cancel("")) == 2
    assert store.list() == []


def test_timer_cancel_unknown_returns_empty(state_dir, clock):
    store = TimerStore(clock=clock)
    store.set(300, "tea")
    assert store.cancel("banana") == []
    assert len(store.list()) == 1


def test_timer_pop_due_fires_once(state_dir, clock):
    store = TimerStore(clock=clock)
    timer = store.set(60, "tea")
    clock.advance(61)
    fired = store.pop_due()
    assert [item.id for item in fired] == [timer.id]
    assert store.pop_due() == []
    assert store.list() == []


def test_timer_expired_without_pop_is_not_listed(state_dir, clock):
    store = TimerStore(clock=clock)
    store.set(30, "quick")
    clock.advance(31)
    assert store.list() == []
    assert len(store.pop_due()) == 1


def test_timer_limit(state_dir, clock):
    store = TimerStore(clock=clock)
    for index in range(MAX_ACTIVE_TIMERS):
        store.set(60, f"timer {index}")
    with pytest.raises(ValueError):
        store.set(60, "one too many")


def test_timer_corrupt_file_raises(state_dir, clock):
    paths.ensure_dir()
    paths.timers_path().write_text("{broken", encoding="utf-8")
    with pytest.raises(StateError):
        TimerStore(clock=clock).list()


def test_timer_describe(state_dir, clock):
    store = TimerStore(clock=clock)
    store.set(60, "tea")
    described = store.describe()
    assert described["active"] == 1
    assert described["path"].endswith("timers.json")


# ── alarms ────────────────────────────────────────────────────────────────


def test_next_occurrence_today_and_tomorrow(clock):
    moment = clock()
    later = next_occurrence(moment, moment.hour + 1, 0)
    assert later.date() == moment.date()
    earlier = next_occurrence(moment, moment.hour - 1, 0)
    assert earlier.date() == (moment + timedelta(days=1)).date()


def test_alarm_set_list_and_next_occurrence(state_dir, clock):
    store = AlarmStore(clock=clock)
    alarm = store.set(7, 30, repeat="once", label="wake")
    assert alarm.at == "07:30"
    assert alarm.repeat == "once"
    assert alarm.due is not None
    assert store.list()[0].id == alarm.id


def test_alarm_daily_advances_after_firing(state_dir, clock):
    store = AlarmStore(clock=clock)
    alarm = store.set(7, 30, repeat="daily", label="wake")
    clock.advance(30 * 3600)
    fired = store.pop_due()
    assert len(fired) == 1
    remaining = store.list()
    assert len(remaining) == 1
    assert remaining[0].state == "active"
    assert remaining[0].next_at != alarm.next_at


def test_alarm_once_is_done_after_firing(state_dir, clock):
    store = AlarmStore(clock=clock)
    store.set(7, 30, repeat="once", label="wake")
    clock.advance(30 * 3600)
    assert len(store.pop_due()) == 1
    assert store.list() == []
    assert store.pop_due() == []


def test_alarm_cancel_by_label(state_dir, clock):
    store = AlarmStore(clock=clock)
    first = store.set(7, 0, label="wake")
    store.set(8, 0, label="meds")
    cancelled = store.cancel("wake")
    assert [alarm.id for alarm in cancelled] == [first.id]
    assert [alarm.label for alarm in store.list()] == ["meds"]


def test_alarm_rejects_bad_input(state_dir, clock):
    store = AlarmStore(clock=clock)
    with pytest.raises(ValueError):
        store.set(7, 0, repeat="weekly")
    with pytest.raises(ValueError):
        store.set(24, 0)


def test_alarm_corrupt_file_raises(state_dir, clock):
    paths.ensure_dir()
    paths.alarms_path().write_text("nope", encoding="utf-8")
    with pytest.raises(StateError):
        AlarmStore(clock=clock).list()


def test_alarm_describe(state_dir, clock):
    store = AlarmStore(clock=clock)
    store.set(7, 0, label="wake")
    assert store.describe()["active"] == 1


# ── days, languages, two processes ───────────────────────────────────────


def test_an_alarm_for_tomorrow_is_not_todays(state_dir, clock):
    ahead = clock() + timedelta(hours=1)
    store = AlarmStore(clock=clock)
    alarm = store.set(ahead.hour, ahead.minute, days=1)
    assert alarm.due.date() == (clock() + timedelta(days=1)).date()


def test_a_weekday_is_the_coming_one(state_dir, clock):
    store, today = AlarmStore(clock=clock), clock().weekday()
    ahead, before = clock() + timedelta(hours=1), clock() - timedelta(hours=1)
    assert store.set(ahead.hour, ahead.minute, weekday=today).due.date() == clock().date()
    assert (store.set(before.hour, before.minute, weekday=today).due.date() - clock().date()).days == 7
    for day in range(7):
        due = store.set(12, 0, weekday=day).due
        assert due.weekday() == day and clock() < due <= clock() + timedelta(days=7)


def test_the_day_is_said_and_listed(make_engine, clock):
    engine = make_engine()
    day = (clock() + timedelta(days=4)).weekday()
    english = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()[day]
    assert f"on {english}" in engine.ask(f"remind me to call mum on {english} at eight").speech
    assert f"on {english}" in engine.ask("what alarms are set").speech


def test_an_alarm_keeps_its_hour_when_the_clocks_change(state_dir):
    """On the computer's own clock, so it proves most where daylight saving exists."""
    now = datetime.now().astimezone()
    for days in range(0, 366, 5):
        assert on_day(now, days, 8, 0).astimezone().replace(tzinfo=None).time().isoformat() == "08:00:00"
    store = AlarmStore()
    store.set(8, 0, repeat="daily")
    for days in range(30, 390, 30):
        store.pop_due((now + timedelta(days=days)).astimezone())
        assert store.list()[0].due.astimezone().hour == 8


def test_a_time_already_over_today_is_refused(state_dir, clock):
    before = clock() - timedelta(minutes=5)
    with pytest.raises(PastTime):
        AlarmStore(clock=clock).set(before.hour, before.minute, days=0)


def test_this_morning_is_not_tomorrow_morning(make_engine, clock):
    at_noon = clock().astimezone().replace(hour=12, minute=0)
    clock.advance((at_noon - clock()).total_seconds())
    engine = make_engine()
    assert not engine.ask("set an alarm for 7 this morning").ok
    assert AlarmStore(clock=clock).list() == []
    assert engine.ask("set an alarm for 7 this evening").ok


@pytest.mark.parametrize("day", [{"days": 1}, {"weekday": 0}])
def test_a_daily_alarm_never_drops_the_day_it_was_given(state_dir, clock, day):
    with pytest.raises(ValueError, match="daily"):
        AlarmStore(clock=clock).set(8, 0, repeat="daily", **day)


def test_an_announcement_keeps_the_language_it_was_asked_in(make_engine, clock):
    make_engine().ask("напомни через минуту позвонить маме")
    clock.advance(61)
    restarted = make_engine()  # it has heard nothing yet, so it would answer in English
    due = restarted.due_announcements()
    assert [(d.language, d.speech) for d in due] == [("ru", "Время вышло: позвонить маме.")]


def test_cancel_by_time(make_engine):
    engine = make_engine()
    engine.ask("set an alarm for 7:30")
    engine.ask("set an alarm for 9:00")
    engine.ask("set a timer for 10 minutes")
    engine.ask("set a timer for 20 minutes")
    assert engine.ask("cancel the 7:30 alarm").ok and engine.ask("cancel the 10 minute timer").ok
    assert [a.at for a in engine.alarms.list()] == ["09:00"]
    assert [t.seconds for t in engine.timers.list()] == [1200]


def test_changes_from_two_places_do_not_undo_each_other(state_dir, clock):
    def add(number):
        TimerStore(clock=clock).set(600, f"t{number}")

    threads = [threading.Thread(target=add, args=(n,)) for n in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(TimerStore(clock=clock).list()) == 12


def test_finished_timers_do_not_pile_up(state_dir, clock):
    store = TimerStore(clock=clock)
    keep = store.set(100000, "running")
    for number in range(KEEP_FINISHED + 10):
        store.set(600, f"over {number}")
        store.cancel(f"over {number}")
    assert len(store.load()) == KEEP_FINISHED + 1
    assert [t.id for t in store.list()] == [keep.id]


@pytest.mark.parametrize("said, asked, answer, check", [
    ("set a timer", "For how long?", "ten minutes", lambda e: [t.seconds for t in e.timers.list()] == [600]),
    ("поставь таймер", "На сколько?", "полтора часа", lambda e: [t.seconds for t in e.timers.list()] == [5400]),
    ("set an alarm", "For what time?", "half past seven", lambda e: [a.at for a in e.alarms.list()] == ["07:30"]),
    ("réveille-moi", "Pour quelle heure ?", "sept heures et quart",
     lambda e: [a.at for a in e.alarms.list()] == ["07:15"]),
])
def test_a_missing_time_is_asked_for(make_engine, said, asked, answer, check):
    engine = make_engine()
    first = engine.ask(said)
    assert (first.speech, bool(first.needs_slot)) == (asked, True)
    assert engine.ask(answer).ok and check(engine)


def test_reminders_are_listed_and_cancelled_by_name(make_engine):
    engine = make_engine()
    engine.ask("remind me to call mum in 10 minutes")
    engine.ask("remind me to feed the cat tomorrow at 9")
    engine.ask("set a timer for 5 minutes")
    said = engine.ask("what reminders do i have").speech
    assert "call mum" in said and "feed the cat" in said
    which = engine.ask("cancel the reminder")
    assert which.needs_slot and len(engine.timers.list()) == 2
    assert engine.ask("the cat").ok and engine.alarms.list() == []
    assert engine.ask("cancel my reminders").ok
    assert [t.seconds for t in engine.timers.list()] == [300]  # a plain timer is not a reminder


def test_an_answer_that_is_no_time_sets_nothing(make_engine):
    engine = make_engine()
    engine.ask("set a timer")
    assert not engine.ask("bananas").ok and engine.timers.list() == []
