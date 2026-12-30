"""The plugin's own catalogs stay in step, and the live ICS provider keeps date-only semantics."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from conftest import calendar_text, vevent

from navig_calendar import coaching, i18n
from navig_calendar.ics import ICSCalendarProvider

LOCALES = Path(__file__).resolve().parents[1] / "navig_calendar" / "locales"
SOURCE = Path(__file__).resolve().parents[1] / "navig_calendar"


def _load(lang: str) -> dict[str, str]:
    return json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))


def test_every_language_has_the_same_keys_in_sorted_order():
    english = _load("en")
    assert list(english) == sorted(english)
    for lang in i18n.LANGUAGES:
        catalog = _load(lang)
        assert set(catalog) == set(english), lang
        assert list(catalog) == sorted(catalog), lang


def test_placeholders_match_across_languages():
    english = _load("en")
    for lang in ("ru", "fr"):
        catalog = _load(lang)
        for key, template in english.items():
            assert set(re.findall(r"\{(\w+)\}", catalog[key])) == set(re.findall(r"\{(\w+)\}", template)), (lang, key)


def test_every_key_the_code_asks_for_exists():
    english = _load("en")
    used: set[str] = set()
    for path in SOURCE.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        used.update(re.findall(r"""\bt\(\s*["']([a-z_.]+)["']""", text))
    used = {key for key in used if not key.endswith(".")}  # "status." + … is built at run time
    assert len(used) > 40  # the scan really found the call sites
    assert used - set(english) == set()


def test_dynamic_keys_cover_every_status_and_mode():
    english = _load("en")
    from navig_calendar.agenda import STATUSES
    from navig_calendar.prefs import MODES

    assert {f"status.{s}" for s in STATUSES} <= set(english)
    assert {f"mode.{m}" for m in MODES} <= set(english)


def test_messages_are_written_in_the_chosen_language_and_fall_back_safely():
    assert i18n.t("btn.done", "ru") == "Готово"
    assert i18n.t("btn.done", "xx") == "Done"  # an unknown language reads English
    assert i18n.t("no.such.key", "ru") == "no.such.key"  # never lost, never a crash
    assert i18n.t("brief.title", "ru") == "brief.title" or "{date}" not in i18n.t("brief.title", "ru", date="x")
    assert i18n.fmt_day(date(2027, 1, 4), "ru") == "пн, 4 янв"
    assert i18n.fmt_day("2027-01-04", "fr") == "lun. 4 janv."
    assert i18n.fmt_month(date(2027, 8, 1), "ru") == "Август 2027"
    assert i18n.language_for({"language": "fr"}) == "fr"


# ── the live provider (navig calendar list / the proactive engine's feed) ────


def _provider(tmp_path, events):
    path = tmp_path / "feed.ics"
    path.write_bytes(calendar_text("Feed", events))
    return ICSCalendarProvider(path=path)


def test_the_live_provider_marks_all_day_at_the_parser_not_from_midnight(tmp_path):
    provider = _provider(
        tmp_path,
        [
            vevent("d@x", "Plan the week", start="20270105", end="20270106"),
            vevent("m@x", "Deploy window", start="20270105T000000", end="20270105T003000", all_day=False),
        ],
    )

    events = asyncio.run(provider.list_events(datetime(2027, 1, 4), datetime(2027, 1, 7)))
    by_title = {e.title: e for e in events}

    # Both start at 00:00 on the 5th — only the parser can tell them apart, and it did.
    assert by_title["Plan the week"].start == by_title["Deploy window"].start == datetime(2027, 1, 5)
    assert by_title["Plan the week"].all_day is True
    assert by_title["Deploy window"].all_day is False


def test_an_all_day_entry_is_still_in_range_after_its_midnight_has_passed(tmp_path):
    provider = _provider(tmp_path, [vevent("d@x", "Today's plan", start="20270105", end="20270106")])
    afternoon = datetime(2027, 1, 5, 15, 0)

    today = asyncio.run(provider.list_events(afternoon, afternoon + timedelta(hours=2)))
    tomorrow = asyncio.run(provider.list_events(datetime(2027, 1, 6, 0, 0), datetime(2027, 1, 6, 9, 0)))

    assert [e.title for e in today] == ["Today's plan"]
    assert tomorrow == []  # DTEND is exclusive: it does not leak into the 6th


def test_a_date_with_no_end_is_one_day_not_one_hour(tmp_path):
    provider = _provider(tmp_path, [vevent("d@x", "Trip", start="20270105")])

    (event,) = asyncio.run(provider.list_events(datetime(2027, 1, 5), datetime(2027, 1, 6)))

    assert event.end - event.start == timedelta(days=1)


# ── the deterministic coach ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "kind", "minutes"),
    [
        ("Устал, есть только пять минут", "minutes", 5),
        ("I only have 15 minutes", "minutes", 15),
        ("j'ai dix minutes", "minutes", 10),
        ("у меня полчаса", "minutes", 30),
        ("готово", "done", None),
        ("Done!", "done", None),
        ("начал", "started", None),
        ("не сегодня", "skip", None),
        ("помоги", "help", None),
        ("what's the weather like", None, None),
        ("", None, None),
    ],
)
def test_short_replies_are_read_narrowly(text, kind, minutes):
    reply = coaching.interpret(text)

    assert (reply.kind, reply.minutes) == (kind, minutes)


def test_a_result_with_a_problem_is_split_into_what_was_done_and_what_is_in_the_way():
    reply = coaching.interpret("Оба варианта проверил, со вторым ошибка")

    assert (reply.kind, reply.progress, reply.blocker) == ("blocked", "Оба варианта проверил", "со вторым ошибка")


def test_steps_come_only_from_the_entry_itself():
    item = {"title": "Evening out", "description": "", "key": "k"}
    described = {"title": "Login check", "description": "Open a clean profile. Repeat with the key; write it down.", "key": "k"}

    assert coaching.steps_of(item) == [] and coaching.checklist(item) is None
    assert coaching.first_step(item) == "Evening out"
    assert coaching.steps_of(described) == ["Open a clean profile.", "Repeat with the key", "write it down."]
    assert coaching.trim_for(described, 5) == ("Open a clean profile.", ["Repeat with the key", "write it down."])
    assert coaching.trim_for(described, 25)[0] == "Open a clean profile.; Repeat with the key"


def test_credentials_are_redacted_everywhere_text_is_reused():
    token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0"
    item = {"title": "Rotate", "description": f"Use {token} to log in. Then revoke it.", "key": "k"}

    assert token not in " ".join(coaching.steps_of(item))
    assert coaching.redact(f"key {token}") == "key [redacted]"
    assert coaching.redact("an ordinary sentence about login") == "an ordinary sentence about login"
