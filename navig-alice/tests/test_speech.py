"""Spoken lines in three languages: wording, hints and honest failures."""

from __future__ import annotations

import pytest

from navig_alice import speech
from navig_alice.config import INSTALL_HINT

ALL_LANGUAGES = ("ru", "en", "fr")

CODES = (
    "greeting", "help", "fallback", "which_device", "ask_which_device",
    "vacuum_question", "ask_refused", "stop", "cancel", "apology", "ping",
    "device_on", "device_off", "device_toggle", "tv_on", "tv_off", "already_on",
    "already_off", "device_failed", "value_set", "value_failed", "vacuum",
    "vacuum_failed", "vacuum_missing", "no_navig", "no_home", "missing_command",
    "status_home", "status", "status_none", "lights", "tv", "no_lights", "no_tv",
    "brief", "brief_missing", "devices", "devices_empty", "scan", "providers",
    "command_failed",
)

PARAMS = {
    "device": "лампа",
    "action": "on",
    "value": "40",
    "number": "40",
    "kind": "brightness",
    "reason": "missing",
    "command": "navig home on lamp",
    "text": "all quiet",
    "count": 3,
    "names": ["Lamp", "TV"],
    "more": 1,
    "hosts": 5,
    "candidates": 1,
    "ready": ["lan"],
    "missing": ["cloud"],
    "devices": 3,
    "responding": 2,
    "vacuum": "cleaning",
    "on": True,
    "model": "Fire TV",
    "app": "YouTube",
}


@pytest.mark.parametrize("code", CODES)
@pytest.mark.parametrize("lang", ALL_LANGUAGES)
def test_every_code_renders_in_every_language(code, lang):
    line = speech.render(code, PARAMS, lang)
    assert line.strip()
    assert "\n" not in line


def test_an_unknown_language_falls_back_to_russian():
    assert speech.language_for_locale("de-DE") == "ru"
    assert speech.language_for_locale("") == "ru"
    assert speech.language_for_locale("en-US") == "en"
    assert speech.language_for_locale("fr-FR") == "fr"
    assert speech.language_for_locale("ru") == "ru"


def test_an_unknown_code_renders_the_fallback_line():
    assert speech.render("does_not_exist", {}, "ru") == speech.render("fallback", {}, "ru")


def test_a_missing_parameter_does_not_crash_the_renderer():
    assert speech.render("device_on", {}, "ru")


def test_success_speaks_the_device_in_the_request_language():
    assert "лампу" in speech.render("device_on", {"action": "on", "device": "лампу"}, "ru")
    assert "lamp" in speech.render("device_on", {"action": "on", "device": "lamp"}, "en")
    assert "lampe" in speech.render("device_on", {"action": "on", "device": "lampe"}, "fr")


def test_a_russian_failure_carries_an_english_clause():
    line = speech.render("device_failed",
                         {"action": "on", "device": "лампа", "reason": "error",
                          "command": "navig home on лампа"}, "ru")
    assert "Не получилось" in line
    assert "couldn't" in line


def test_failures_name_the_install_command():
    for lang in ALL_LANGUAGES:
        line = speech.render("no_home", {"command": "navig home on lamp"}, lang)
        assert INSTALL_HINT in line


def test_a_failure_names_the_command_to_check():
    line = speech.render("device_failed",
                         {"action": "off", "device": "lamp", "reason": "error",
                          "command": "navig home off lamp"}, "en")
    assert "navig home off lamp" in line


def test_a_timeout_failure_says_the_command_timed_out():
    line = speech.render("device_failed",
                         {"action": "on", "device": "lamp", "reason": "timeout",
                          "command": "navig home on lamp"}, "en")
    assert "timed out" in line


def test_an_empty_inventory_failure_explains_how_to_add_a_device():
    line = speech.render("device_failed",
                         {"action": "on", "device": "lamp", "reason": "no_inventory",
                          "command": "navig home on lamp"}, "en")
    assert "inventory is empty" in line
    assert "navig home add" in line


def test_no_navig_mentions_installing_navig():
    assert "pip install navig" in speech.render("no_navig", {}, "en")


def test_a_missing_command_names_the_command():
    line = speech.render("missing_command", {"command": "navig lights"}, "en")
    assert "navig lights" in line
    assert INSTALL_HINT in line


def test_russian_plural_forms():
    assert speech.ru_plural(1, "устройство", "устройства", "устройств") == "устройство"
    assert speech.ru_plural(2, "устройство", "устройства", "устройств") == "устройства"
    assert speech.ru_plural(5, "устройство", "устройства", "устройств") == "устройств"
    assert speech.ru_plural(11, "устройство", "устройства", "устройств") == "устройств"
    assert speech.ru_plural(21, "устройство", "устройства", "устройств") == "устройство"


@pytest.mark.parametrize(("count", "fragment"), [
    (1, "Дома 1 устройство"),
    (2, "Дома 2 устройства"),
    (5, "Дома 5 устройств"),
])
def test_status_home_uses_the_right_russian_plural(count, fragment):
    line = speech.render("status_home", {"devices": count, "responding": count}, "ru")
    assert fragment in line


def test_status_home_mentions_the_vacuum_state():
    line = speech.render("status_home", {"devices": 1, "responding": 1, "vacuum": "cleaning"},
                         "ru")
    assert "cleaning" in line


def test_status_lights_lists_ready_and_missing_providers():
    line = speech.render("lights", {"ready": ["lan", "ha"], "missing": ["cloud"]}, "en")
    assert "lan" in line and "ha" in line and "cloud" in line


def test_status_lights_without_any_provider_is_actionable():
    line = speech.render("lights", {"ready": [], "missing": ["lan", "cloud"]}, "en")
    assert "no provider is configured" in line


def test_status_tv_says_on_and_off():
    assert "on" in speech.render("tv", {"on": True, "model": "Fire TV", "app": "YouTube"}, "en")
    assert "off" in speech.render("tv", {"on": False, "model": "Fire TV"}, "en")


def test_devices_lists_the_names_and_the_remainder():
    line = speech.render("devices", {"count": 3, "names": ["Lamp", "TV"], "more": 1}, "en")
    assert "Lamp" in line and "TV" in line and "1 more" in line


def test_scan_reports_hosts_and_candidates():
    line = speech.render("scan", {"hosts": 5, "candidates": 2}, "en")
    assert "5 hosts" in line and "2 smart-home candidates" in line


def test_providers_with_nothing_ready_is_honest():
    line = speech.render("providers", {"ready": [], "missing": ["ha"]}, "en")
    assert "none configured" in line


def test_brief_falls_back_when_the_text_is_empty():
    line = speech.render("brief", {"text": ""}, "en")
    assert "brief command isn't installed" in line


def test_french_status_phrases_exist():
    assert "Maison" in speech.render("status_home", {"devices": 2, "responding": 2}, "fr")
    assert "Lampes" in speech.render("lights", {"ready": ["lan"], "missing": []}, "fr")


def test_the_greeting_names_what_to_say():
    for lang in ALL_LANGUAGES:
        line = speech.render("greeting", {}, lang)
        assert "NAVIG" in line
