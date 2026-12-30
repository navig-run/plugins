"""The calendar's own words, in the user's language.

The catalogs ship inside the plugin (``locales/<lang>.json``) so the same messages read the
same whether navig is installed or not. The language is the one the user chose for the
calendar; when they chose none it follows the brain's language, and without navig it is
English.

Dates are formatted here too, from small tables rather than the process locale — a server
whose locale is ``C`` must still write "пн, 4 янв".
"""

from __future__ import annotations

import json
from datetime import date
from functools import lru_cache
from importlib import resources
from typing import Any

__all__ = ["LANGUAGES", "fmt_day", "fmt_month", "language_for", "t"]

LANGUAGES = ("en", "ru", "fr")

_WEEKDAYS = {
    "en": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
    "ru": ("пн", "вт", "ср", "чт", "пт", "сб", "вс"),
    "fr": ("lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."),
}
_MONTHS_SHORT = {
    "en": ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
    "ru": ("янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"),
    "fr": ("janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."),
}
_MONTHS = {
    "en": ("January", "February", "March", "April", "May", "June", "July", "August", "September",
           "October", "November", "December"),
    "ru": ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь",
           "Октябрь", "Ноябрь", "Декабрь"),
    "fr": ("Janvier", "Février", "Mars", "Avril", "Mai", "Juin", "Juillet", "Août", "Septembre",
           "Octobre", "Novembre", "Décembre"),
}


@lru_cache(maxsize=8)
def _catalog(lang: str) -> dict[str, str]:
    try:
        raw = resources.files("navig_calendar").joinpath("locales", f"{lang}.json").read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, ModuleNotFoundError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def language_for(prefs: dict[str, Any] | None = None) -> str:
    """The language to write in: the user's calendar choice, else the brain's, else English."""
    chosen = str((prefs or {}).get("language") or "").strip().lower()[:2]
    if chosen in LANGUAGES:
        return chosen
    try:
        from navig.core.i18n import current_language  # noqa: PLC0415

        brain = str(current_language() or "").lower()[:2]
    except Exception:  # noqa: BLE001 - no navig, or an unreadable language: English
        brain = ""
    return brain if brain in LANGUAGES else "en"


def t(key: str, lang: str = "en", **fields: Any) -> str:
    """One message. An unknown key or a missing field degrades to English, then to the key
    itself — a message is never lost to a catalog gap."""
    for candidate in (lang if lang in LANGUAGES else "en", "en"):
        template = _catalog(candidate).get(key)
        if template is None:
            continue
        try:
            return template.format(**fields)
        except (KeyError, IndexError, ValueError):
            continue
    return key


def fmt_day(day: date | str, lang: str = "en") -> str:
    """``Mon 4 Jan`` / ``пн, 4 янв`` / ``lun. 4 janv.``"""
    if isinstance(day, str):
        day = date.fromisoformat(day[:10])
    lang = lang if lang in LANGUAGES else "en"
    weekday, month = _WEEKDAYS[lang][day.weekday()], _MONTHS_SHORT[lang][day.month - 1]
    return f"{weekday}, {day.day} {month}" if lang == "ru" else f"{weekday} {day.day} {month}"


def fmt_month(day: date | str, lang: str = "en") -> str:
    if isinstance(day, str):
        day = date.fromisoformat(day[:10])
    lang = lang if lang in LANGUAGES else "en"
    return f"{_MONTHS[lang][day.month - 1]} {day.year}"
