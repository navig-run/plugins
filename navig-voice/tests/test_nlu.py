"""The rules NLU: intents, slots, languages, durations and clock times."""

from __future__ import annotations

import pytest

from navig_voice import nlu

EN_CASES = [
    ("turn on the desk lamp", "home.power", {"device": "desk lamp", "action": "on"}),
    ("switch off the office light", "home.power", {"device": "office light", "action": "off"}),
    ("toggle the desk lamp", "home.power", {"device": "desk lamp", "action": "toggle"}),
    ("the desk lamp off", "home.power", {"device": "desk lamp", "action": "off"}),
    ("set the desk lamp to 40 percent", "home.set",
     {"device": "desk lamp", "attribute": "brightness", "value": 40}),
    ("dim the desk lamp to 20", "home.set",
     {"device": "desk lamp", "attribute": "brightness", "value": 20}),
    ("set the desk lamp colour to #ff8800", "home.set",
     {"device": "desk lamp", "attribute": "color", "value": "#ff8800"}),
    ("set the desk lamp temperature to 2700", "home.set",
     {"device": "desk lamp", "attribute": "temp", "value": 2700}),
    ("start the vacuum", "home.vacuum", {"action": "start"}),
    ("send the vacuum home", "home.vacuum", {"action": "dock"}),
    ("spot clean the vacuum", "home.vacuum", {"action": "spot"}),
    ("set the thermostat to 22", "home.climate", {"action": "temp", "value": 22.0}),
    ("set the clim mode to cool", "home.climate", {"action": "mode", "value": "cool"}),
    ("run the movie scene", "home.scene", {"scene": "movie"}),
    ("set a timer for 5 minutes", "timers.set", {"seconds": 300}),
    ("set a 90 second timer", "timers.set", {"seconds": 90}),
    ("timer 1h30", "timers.set", {"seconds": 5400}),
    ("what timers are running", "timers.list", {}),
    ("list my timers", "timers.list", {}),
    ("cancel the tea timer", "timers.cancel", {"which": "tea"}),
    ("cancel all timers", "timers.cancel", {"which": ""}),
    ("set an alarm for 7:30", "alarms.set", {"hour": 7, "minute": 30}),
    ("wake me at 7:30 pm", "alarms.set", {"hour": 19, "minute": 30}),
    ("set an alarm for 6:45 every day", "alarms.set",
     {"hour": 6, "minute": 45, "repeat": "daily"}),
    ("list my alarms", "alarms.list", {}),
    ("cancel my alarms", "alarms.cancel", {}),
    ("status", "status", {}),
    ("what's the status", "status", {}),
    ("how is the house", "status", {}),
    ("what time is it", "time", {"kind": "time"}),
    ("what's the date", "time", {"kind": "date"}),
    ("what can you do", "help", {}),
    ("who are you", "persona.identity", {}),
    ("hello", "persona.greet", {}),
    ("thanks", "persona.thanks", {}),
    ("call me Alex", "profile.set_name", {"name": "Alex"}),
    ("turn off everything", "home.power", {"device": "everything", "action": "off"}),
    ("turn on", "home.power", {"device": "", "action": "on"}),
]


@pytest.mark.parametrize("text,intent,slots", EN_CASES)
def test_english_intents(text, intent, slots):
    parsed = nlu.parse(text)
    assert parsed.intent == intent
    assert parsed.language == "en"
    for key, value in slots.items():
        assert parsed.slot(key) == value, f"{key}: {parsed.slots}"


FR_CASES = [
    ("allume la lampe du bureau", "home.power", {"action": "on", "device": "lampe du bureau"}),
    ("éteins la lumière", "home.power", {"action": "off", "device": "lumière"}),
    ("règle la lampe du bureau à 40 pour cent", "home.set",
     {"device": "lampe du bureau", "attribute": "brightness", "value": 40}),
    ("mets un minuteur de cinq minutes", "timers.set", {"seconds": 300}),
    ("mets un réveil à 7h30", "alarms.set", {"hour": 7, "minute": 30}),
    ("démarre l'aspirateur", "home.vacuum", {"action": "start"}),
    ("quelle heure est-il", "time", {}),
    ("statut de la maison", "status", {}),
    ("qui es-tu", "persona.identity", {}),
    ("appelle-moi Alex", "profile.set_name", {"name": "Alex"}),
]


@pytest.mark.parametrize("text,intent,slots", FR_CASES)
def test_french_intents(text, intent, slots):
    parsed = nlu.parse(text)
    assert parsed.intent == intent
    assert parsed.language == "fr"
    for key, value in slots.items():
        assert parsed.slot(key) == value, f"{key}: {parsed.slots}"


RU_CASES = [
    ("включи лампу", "home.power", {"action": "on", "device": "лампу"}),
    ("выключи свет", "home.power", {"action": "off", "device": "свет"}),
    ("установи яркость лампы на 40", "home.set",
     {"device": "лампы", "attribute": "brightness", "value": 40}),
    ("поставь таймер на пять минут", "timers.set", {"seconds": 300}),
    ("поставь будильник на 7:30", "alarms.set", {"hour": 7, "minute": 30}),
    ("запусти пылесос", "home.vacuum", {"action": "start"}),
    ("который час", "time", {}),
    ("статус дома", "status", {}),
    ("кто ты", "persona.identity", {}),
    ("зови меня Алекс", "profile.set_name", {"name": "Алекс"}),
]


@pytest.mark.parametrize("text,intent,slots", RU_CASES)
def test_russian_intents(text, intent, slots):
    parsed = nlu.parse(text)
    assert parsed.intent == intent
    assert parsed.language == "ru"
    for key, value in slots.items():
        assert parsed.slot(key) == value, f"{key}: {parsed.slots}"


@pytest.mark.parametrize(
    "text,seconds",
    [
        ("5m", 300),
        ("10min", 600),
        ("90 seconds", 90),
        ("2 hours", 7200),
        ("1h30", 5400),
        ("1 hour 30 minutes", 5400),
        ("cinq minutes", 300),
        ("une heure", 3600),
        ("demi heure", 1800),
        ("пять минут", 300),
        ("полчаса", 1800),
        ("2 часа", 7200),
        ("half an hour", 1800),
        ("5", 300),
    ],
)
def test_parse_duration(text, seconds):
    assert nlu.parse_duration(text) == seconds


def test_parse_duration_rejects_non_durations():
    assert nlu.parse_duration("the desk lamp") is None
    assert nlu.parse_duration("") is None


@pytest.mark.parametrize(
    "text,clock",
    [
        ("7:30", (7, 30)),
        ("7h30", (7, 30)),
        ("7 h 30", (7, 30)),
        ("7:30 pm", (19, 30)),
        ("7:30 am", (7, 30)),
        ("seven thirty", (7, 30)),
        ("sept heures trente", (7, 30)),
        ("семь тридцать", (7, 30)),
        ("19:05", (19, 5)),
        ("midi", (12, 0)),
        ("minuit", (0, 0)),
        ("7", (7, 0)),
    ],
)
def test_parse_clock(text, clock):
    assert nlu.parse_clock(text) == clock


def test_parse_clock_rejects_invalid():
    assert nlu.parse_clock("99:99") is None
    assert nlu.parse_clock("the lamp") is None


def test_parse_number_words():
    assert nlu.parse_number("twenty five") == 25
    assert nlu.parse_number("quatre vingt dix") == 90
    assert nlu.parse_number("сорок два") == 42
    assert nlu.parse_number("12") == 12


def test_language_detection():
    assert nlu.detect_language("allume la lampe") == "fr"
    assert nlu.detect_language("включи лампу") == "ru"
    assert nlu.detect_language("turn on the lamp") == "en"


def test_fold_keeps_cyrillic_letters():
    folded = nlu.fold("таймер который каждый")
    assert "таймер" in folded
    assert "который" in folded
    assert "каждый" in folded


def test_normalize_handles_punctuation_and_times():
    assert nlu.normalize("Turn on the desk lamp!") == "Turn on the desk lamp"
    assert nlu.normalize("7.30") == "7:30"
    assert nlu.normalize("l'ampoule") == "l ampoule"


@pytest.mark.parametrize(
    "text,device",
    [
        ("turn on the desk lamp please", "desk lamp"),
        ("allume la lampe du bureau", "lampe du bureau"),
        ("turn on LA LAMPE", "LAMPE"),
    ],
)
def test_device_articles_are_stripped(text, device):
    parsed = nlu.parse(text)
    assert parsed.slot("device") == device


def test_unknown_intent_is_unknown():
    parsed = nlu.parse("make me a sandwich")
    assert parsed.intent == nlu.UNKNOWN_INTENT
    assert parsed.known is False
    assert parsed.confidence == 0.0


def test_empty_utterance_is_unknown():
    parsed = nlu.parse("   ")
    assert parsed.intent == nlu.UNKNOWN_INTENT


def test_wake_phrase_is_stripped():
    assert nlu.strip_wake_phrase("Hey NAVIG, turn on the lamp") == "turn on the lamp"
    assert nlu.strip_wake_phrase("hey jarvis turn it off") == "turn it off"
    assert nlu.strip_wake_phrase("turn on the lamp") == "turn on the lamp"


def test_wake_phrase_alone_is_empty():
    assert nlu.strip_wake_phrase("hey navig") == ""


def test_intents_cover_every_rule():
    declared = set(nlu.INTENTS)
    for rules in nlu.RULES.values():
        for rule in rules:
            assert rule.intent in declared, rule.intent


def test_typed_slots_for_batch_scope():
    parsed = nlu.parse("turn off everything")
    assert parsed.slot("device") == "everything"
    parsed_fr = nlu.parse("éteins tout")
    assert parsed_fr.intent == "home.power"


def test_explicit_language_overrides_detection():
    parsed = nlu.parse("turn on the desk lamp", "fr")
    assert parsed.intent == "home.power"
    assert parsed.language == "fr"
