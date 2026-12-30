"""Proactive companion — pure scheduling/event logic."""

from __future__ import annotations

from datetime import date, datetime

from navig_companion import proactive


def _cfg(**patch):
    cfg = {**proactive.DEFAULTS}
    cfg.update(patch)
    return cfg


def test_quiet_hours_wrap_midnight():
    cfg = _cfg(quiet_hours={"start": "23:00", "end": "07:30"})
    assert proactive.in_quiet_hours(datetime(2026, 10, 21, 23, 30), cfg)
    assert proactive.in_quiet_hours(datetime(2026, 10, 21, 3, 0), cfg)
    assert not proactive.in_quiet_hours(datetime(2026, 10, 21, 12, 0), cfg)


def test_quiet_hours_same_start_and_end_is_off():
    cfg = _cfg(quiet_hours={"start": "00:00", "end": "00:00"})
    assert not proactive.in_quiet_hours(datetime(2026, 10, 21, 0, 0), cfg)


def test_upcoming_event_today_and_soon():
    event = proactive.upcoming_event(date(2026, 10, 31), window_days=3)
    assert event is not None
    event_id, greetings, days = event
    assert event_id == "halloween"
    assert days == 0
    assert "ru" in greetings


def test_upcoming_event_outside_window():
    assert proactive.upcoming_event(date(2026, 10, 21), window_days=3) is None


def test_money_amount_extraction():
    assert proactive._money_amount("New sale $5.99 on the Microsoft Store") == " — 5.99"
    assert proactive._money_amount("no amount here") == ""


def test_due_requires_enabled_and_interval():
    now = datetime(2026, 10, 21, 12, 0)
    disabled = _cfg(enabled=False)
    assert not proactive.due(disabled, {}, now)
    enabled = _cfg(enabled=True, interval_minutes=45)
    assert proactive.due(enabled, {}, now)
    state = {"last_run": (now.replace(hour=11, minute=30)).isoformat(timespec="seconds")}
    assert not proactive.due(enabled, state, now)


def test_health_lines_exist_for_all_languages():
    for lang in proactive.LANGS:
        assert proactive.HEALTH_TEMPLATES[lang]
        assert proactive.MONEY_TEMPLATES[lang]
