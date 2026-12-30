"""Spoken times: understood whole or refused, never half understood."""

from __future__ import annotations

import pytest

from navig_voice import nlu
from navig_voice.nlu import _en_words, _fr_words, _ru_words


def _fr(number: int) -> str:
    """Hours and minutes are feminine: "vingt et une heures"."""
    words = _fr_words(number)
    return words + "e" if words.endswith("un") else words


@pytest.mark.parametrize("language, say", [
    ("en", lambda h, m: f"{_en_words(h)} {'oh ' if 0 < m < 10 else ''}{_en_words(m)}" if m else f"{_en_words(h)} o'clock"),
    ("fr", lambda h, m: f"{_fr(h)} heures {_fr(m)}" if m else f"{_fr(h)} heures"),
    ("ru", lambda h, m: f"{_ru_words(h)} часов {_ru_words(m)} минут" if m else f"{_ru_words(h)} часов"),
])
def test_every_minute_of_the_day_reads_back(language, say):
    wrong = {say(h, m): nlu.parse_clock(say(h, m), language) for h in range(24) for m in range(60)
             if nlu.parse_clock(say(h, m), language) != (h, m)}
    assert wrong == {}


@pytest.mark.parametrize("language, say", [
    ("en", lambda h, m: f"{_en_words(h)} hours and {_en_words(m)} minutes"),
    ("fr", lambda h, m: f"{_fr(h)} heures et {_fr(m)} minutes"),
    ("ru", lambda h, m: f"{_ru_words(h)} часа {_ru_words(m)} минут"),
])
def test_every_duration_reads_back(language, say):
    wrong = {say(h, m): nlu.parse_duration(say(h, m), language) for h in range(1, 24) for m in range(1, 60)
             if nlu.parse_duration(say(h, m), language) != h * 3600 + m * 60}
    assert wrong == {}


@pytest.mark.parametrize("text, minutes", [
    ("один час 30 минут", 90), ("час тридцать минут", 90), ("час и 15 минут", 75), ("полтора часа", 90),
    ("два с половиной часа", 150), ("на час", 60), ("через минуту", 1), ("двадцать одну минуту", 21),
    ("сто минут", 100), ("1,5 часа", 90),
    ("an hour and a half", 90), ("two and a half hours", 150), ("one hundred and twenty minutes", 120),
    ("1.5 hours", 90), ("three quarters of an hour", 45),
    ("une heure trente", 90), ("deux heures et demie", 150), ("trois quarts d'heure", 45), ("1h30", 90),
])
def test_durations_people_say(text, minutes):
    assert nlu.parse_duration(text) == minutes * 60


@pytest.mark.parametrize("text", ["5 minutes ago", "10 apples", "5 minutes or 10 minutes", "about", "minutes",
                                  "zero minutes", "2.25 hours", "5 minutes 3 hours"])
def test_an_unclear_duration_is_refused(text):
    assert nlu.parse_duration(text) is None


@pytest.mark.parametrize("text, clock", [
    ("half past seven", (7, 30)), ("quarter to eight", (7, 45)), ("a quarter past 6 pm", (18, 15)),
    ("ten to one pm", (12, 50)), ("7am", (7, 0)), ("12 am", (0, 0)), ("12 pm", (12, 0)), ("8 this evening", (20, 0)),
    ("quarter past midnight", (0, 15)), ("quarter to midnight", (23, 45)),
    ("huit heures et demie", (8, 30)), ("neuf heures moins le quart", (8, 45)), ("midi et demi", (12, 30)),
    ("7 heures moins 10", (6, 50)), ("7h30 du soir", (19, 30)),
    ("8 утра", (8, 0)), ("половина восьмого", (7, 30)), ("полвосьмого вечера", (19, 30)),
    ("без четверти восемь", (7, 45)), ("без десяти семь", (6, 50)), ("четверть восьмого", (7, 15)), ("в половине восьмого", (7, 30)),
    ("час дня", (13, 0)), ("12 ночи", (0, 0)), ("три часа ночи", (3, 0)), ("11 вечера", (23, 0)), ("полночь", (0, 0)),
])
def test_clock_times_people_say(text, clock):
    assert nlu.parse_clock(text) == clock


@pytest.mark.parametrize("text", ["monday at eight", "seven or eight", "15 am", "в понедельник в восемь", "7 percent",
                                  "tomorrow at 7", "25:00", "seven seventy"])
def test_an_unclear_clock_time_is_refused(text):
    """A plain clock time has nowhere to keep "Monday", so it must not drop it."""
    assert nlu.parse_clock(text) is None


@pytest.mark.parametrize("text, days, clock", [
    ("tomorrow at 9", 1, (9, 0)), ("9 am tomorrow", 1, (9, 0)), ("tomorrow morning at half past 7", 1, (7, 30)),
    ("demain matin à 7h30", 1, (7, 30)), ("завтра в 7 утра", 1, (7, 0)), ("послезавтра в 10", 2, (10, 0)),
    ("завтра утром в восемь", 1, (8, 0)),
    # "This" and "tonight" are today, so a time already over is refused, not moved to tomorrow.
    ("7 this morning", 0, (7, 0)), ("this afternoon at 3", 0, (15, 0)), ("8 this evening", 0, (20, 0)),
    ("tonight at 11", 0, (23, 0)), ("8 pm tonight", 0, (20, 0)), ("ce matin à 7h", 0, (7, 0)), ("ce soir à 20h", 0, (20, 0)),
    ("сегодня утром в 7", 0, (7, 0)), ("сегодня вечером в 8", 0, (20, 0)), ("сегодня ночью в 11", 0, (23, 0)),
    # Tonight goes on after midnight.
    ("tonight at 12", None, (0, 0)), ("tonight at half past midnight", None, (0, 30)), ("1 am tonight", None, (1, 0)),
    ("tonight at 2", None, (2, 0)), ("сегодня ночью в 2", None, (2, 0)), ("tonight at quarter to 12", 0, (23, 45)),
    ("tonight at quarter to 1", None, (0, 45)),
    ("tomorrow night at 11", 1, (23, 0)), ("in the evening at 8", None, (20, 0)),
])
def test_a_day_is_kept(text, days, clock):
    found = nlu.parse_when(text)
    assert (found.days, found.hour, found.minute) == (days, *clock)


@pytest.mark.parametrize("text, seconds, label", [
    ("remind me in 10 minutes to call mum", 600, "call mum"),
    ("remind me to call mum in 10 minutes", 600, "call mum"),
    ("напомни мне через 10 минут позвонить маме", 600, "позвонить маме"),
    ("напомни позвонить маме через полчаса", 1800, "позвонить маме"),
    ("rappelle-moi dans 10 minutes d'appeler Hélène", 600, "appeler Hélène"),
    ("rappelle-moi d'appeler Hélène dans une heure", 3600, "appeler Hélène"),
    ("set a 10 minute timer for pasta", 600, "pasta"),
    ("set a pasta timer for 10 minutes", 600, "pasta"),
    ("set a timer for 10 minutes for the pasta", 600, "the pasta"),
    ("поставь мне таймер на 5 минут пожалуйста", 300, ""),
])
def test_a_reminder_keeps_what_it_is_for(text, seconds, label):
    parsed = nlu.parse(text)
    assert (parsed.intent, parsed.slot("seconds"), parsed.slot("label")) == ("timers.set", seconds, label)


@pytest.mark.parametrize("text, clock, label, days", [
    ("remind me at 7 to call mum", (7, 0), "call mum", None),
    ("remind me to call mum tomorrow at 9", (9, 0), "call mum", 1),
    ("напомни завтра в 9 позвонить маме", (9, 0), "позвонить маме", 1),
    ("напомни мне позвонить маме в 7 вечера", (19, 0), "позвонить маме", None),
    ("rappelle-moi à 18h30 de sortir le chien", (18, 30), "sortir le chien", None),
    ("поставь будильник на завтра на 7 утра", (7, 0), "будильник", 1),
    ("set an alarm for tomorrow at 6 am", (6, 0), "alarm", 1),
    ("mets une alarme à 7h", (7, 0), "réveil", None),
    ("remind me tomorrow to call mum at 8", (8, 0), "call mum", 1),
    ("remind me at 8 to call mum tomorrow", (8, 0), "call mum", 1),
    ("remind me tonight to call mum at 8", (20, 0), "call mum", 0),
    ("remind me tonight to call mum at 1", (1, 0), "call mum", None),
    ("напомни завтра позвонить маме в 8", (8, 0), "позвонить маме", 1),
    ("rappelle-moi demain d'appeler maman à 8h", (8, 0), "appeler maman", 1),
    ("remind me the day after tomorrow to pack at 9", (9, 0), "pack", 2),
    # A day inside the text, or one it is about, stays there.
    ("remind me to check the monday report at 8", (8, 0), "check the monday report", None),
    ("remind me at 8 to prepare for tomorrow", (8, 0), "prepare for tomorrow", None),
    ("remind me at 8 to say good night", (8, 0), "say good night", None),
    # "or" inside the thing itself is not a second time.
    ("remind me at 8 to buy two or three apples", (8, 0), "buy two or three apples", None),
    ("remind me at 8 to call mum and dad", (8, 0), "call mum and dad", None),
    ("remind me to buy milk or bread at 8", (8, 0), "buy milk or bread", None),
])
def test_reminders_and_alarms_at_a_time(text, clock, label, days):
    parsed = nlu.parse(text)
    assert parsed.intent == "alarms.set", parsed
    assert ((parsed.slot("hour"), parsed.slot("minute")), parsed.slot("label"), parsed.slot("days")) == (
        clock, label, days)


@pytest.mark.parametrize("text, clock, label, weekday", [
    ("remind me to call mum on Monday at eight", (8, 0), "call mum", 0),
    ("remind me on Monday to call mum at eight", (8, 0), "call mum", 0),
    ("remind me on Monday at eight to call mum", (8, 0), "call mum", 0),
    ("remind me at eight to call mum on Monday", (8, 0), "call mum", 0),
    ("set an alarm for friday at 7:30", (7, 30), "alarm", 4),
    ("wake me up at 9 on sunday", (9, 0), "alarm", 6),
    ("разбуди меня в 9 во вторник", (9, 0), "будильник", 1),
    ("wake me up saturday morning at 9", (9, 0), "alarm", 5),
    ("разбуди меня в понедельник в восемь", (8, 0), "будильник", 0),
    ("напомни во вторник в 7 вечера позвонить маме", (19, 0), "позвонить маме", 1),
    ("напомни позвонить маме в среду в 9", (9, 0), "позвонить маме", 2),
    ("rappelle-moi jeudi à 18h30 de sortir le chien", (18, 30), "sortir le chien", 3),
    ("réveille-moi dimanche à 9h", (9, 0), "réveil", 6),
])
def test_a_weekday_is_kept(text, clock, label, weekday):
    parsed = nlu.parse(text)
    assert parsed.intent == "alarms.set", parsed
    assert ((parsed.slot("hour"), parsed.slot("minute")), parsed.slot("label"), parsed.slot("weekday")) == (
        clock, label, weekday)


@pytest.mark.parametrize("text", [
    "remind me to call mum", "remind me 2 things", "set an alarm for every monday at 8", "set an alarm for next monday at 8",
    "remind me to call mum every monday at 8", "remind me every weekday to take pills at 8",
    "remind me at 8 to take pills every monday", "remind me at 8 to call mum next week",
    "remind me to pay rent on june 5 at 8", "remind me at 8 to pay rent on the 5th",
    "remind me tomorrow to call mum on monday at 8", "remind me to call mum in two days at 8",
    "rappelle-moi d'appeler maman le lundi à 8h", "напомни пить таблетки каждый понедельник в 8",
    "напомни каждый понедельник выпить таблетки в 8", "напомни в 8 позвонить маме на следующей неделе",
    "rappelle-moi d'appeler maman lundi prochain à 8h", "rappelle-moi à 8h d'appeler maman la semaine prochaine",
    # Only the day word is left around the time.
    "remind me every monday at 8", "remind me at 8 next monday", "remind me at 8 every monday", "remind me next friday at 8",
    "rappelle-moi chaque lundi à 8h", "напомни каждый понедельник в 8", "напомни в 8 в следующий понедельник",
    "set an alarm for tomorrow every day at 8", "remind me tomorrow to take pills every day at 8",
    # Two times: neither is picked.
    "remind me at seven or eight to call mum", "remind me at 7 or at 8 to call mum", "remind me at 8 and at 9 to take pills",
    "remind me to call mum at seven or at eight", "remind me at seven to call mum or at eight",
    "remind me in five or ten minutes to call mum", "remind me to call mum in 5 minutes or in 10 minutes",
    "remind me in 5 minutes to call mum or in 10 minutes", "rappelle-moi à 7h ou à 8h d'appeler maman",
    "напомни в семь или в восемь позвонить маме", "напомни позвонить маме в семь или в восемь",
    "напомни через 5 или 10 минут позвонить маме",
])
def test_what_cannot_be_kept_is_not_set(text):
    assert nlu.parse(text).intent not in ("timers.set", "alarms.set")


@pytest.mark.parametrize("text, intent", [
    ("выключи будильник", "alarms.cancel"), ("turn off the alarm", "alarms.cancel"),
    ("éteins le réveil", "alarms.cancel"), ("останови таймер", "timers.cancel"),
    ("how much time is left", "timers.list"), ("сколько осталось", "timers.list"),
    ("combien de temps reste-t-il", "timers.list"), ("what day is it today", "time"),
    ("какой сегодня день", "time"), ("stop", "session.stop"), ("Стоп.", "session.stop"),
    ("arrête", "session.stop"), ("отмена", "session.stop"), ("продолжи", "media.resume"),
    ("set the thermostat to 22.5", "home.climate"), ("включи джаз", "media.play"), ("mets du jazz", "media.play"),
    ("next", "media.next"), ("громкость сорок", "media.volume"), ("разбуди меня через 20 минут", "timers.set"),
    ("включи свет", "home.power"), ("what reminders do i have", "timers.list"),
])
def test_everyday_phrases_reach_the_right_skill(text, intent):
    assert nlu.parse(text).intent == intent


@pytest.mark.parametrize("text, delta", [("louder", 15), ("turn it up", 15), ("погромче", 15), ("plus fort", 15),
                                         ("тише", -15), ("turn the music down", -15), ("baisse le son", -15)])
def test_louder_and_quieter(text, delta):
    parsed = nlu.parse(text)
    assert (parsed.intent, parsed.slot("delta")) == ("media.volume", delta)
