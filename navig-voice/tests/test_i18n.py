"""Localised replies and formatting: every template in all three languages."""

from __future__ import annotations

from datetime import datetime

import pytest

from navig_voice import i18n


def test_every_template_has_every_language():
    assert i18n.check_templates() == []


def test_unknown_template_raises():
    with pytest.raises(KeyError):
        i18n.t("no_such_template", "en")


def test_normalise_language_falls_back_to_english():
    assert i18n.normalise_language("FR") == "fr"
    assert i18n.normalise_language("de") == "en"
    assert i18n.normalise_language(None) == "en"


def test_template_formats_slots():
    assert "desk lamp" in i18n.t("home_on", "en", device="desk lamp")
    assert "lampe" in i18n.t("home_on", "fr", device="lampe")
    assert "лампу" in i18n.t("home_on", "ru", device="лампу")


def test_format_duration_english():
    assert i18n.format_duration(1, "en") == "1 second"
    assert i18n.format_duration(45, "en") == "45 seconds"
    assert i18n.format_duration(300, "en") == "5 minutes"
    assert i18n.format_duration(5400, "en") == "1 hour 30 minutes"
    assert i18n.format_duration(3661, "en") == "1 hour 1 minute 1 second"


def test_format_duration_french():
    assert i18n.format_duration(60, "fr") == "1 minute"
    assert i18n.format_duration(7200, "fr") == "2 heures"


def test_format_duration_russian_plurals():
    assert i18n.format_duration(60, "ru") == "1 минута"
    assert i18n.format_duration(120, "ru") == "2 минуты"
    assert i18n.format_duration(300, "ru") == "5 минут"
    assert i18n.format_duration(3600, "ru") == "1 час"
    assert i18n.format_duration(11 * 60, "ru") == "11 минут"


def test_format_clock_per_language():
    assert i18n.format_clock(7, 30, "en") == "7:30"
    assert i18n.format_clock(7, 0, "en") == "7:00"
    assert i18n.format_clock(7, 30, "fr") == "7 h 30"
    assert i18n.format_clock(7, 0, "fr") == "7 h"
    assert i18n.format_clock(19, 5, "ru") == "19:05"


def test_format_date_is_localised():
    moment = datetime(2026, 10, 21, 9, 0)
    assert i18n.format_date(moment, "en") == "Wednesday 21 October 2026"
    assert i18n.format_date(moment, "fr") == "mercredi 21 octobre 2026"
    assert i18n.format_date(moment, "ru") == "среда, 21 октября 2026"


def test_greeting_key_windows():
    assert i18n.greeting_key(7) == "greeting_morning"
    assert i18n.greeting_key(14) == "greeting_afternoon"
    assert i18n.greeting_key(20) == "greeting_evening"
    assert i18n.greeting_key(2) == "greeting_night"


def test_examples_per_language():
    assert "turn on the desk lamp" in i18n.examples("en")
    assert "allume" in i18n.examples("fr")
    assert "включи" in i18n.examples("ru")
    assert i18n.examples("xx") == i18n.examples("en")
