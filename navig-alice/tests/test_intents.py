"""The local NLU: phrases in Russian, English and French → declared intents."""

from __future__ import annotations

import pytest

from navig_alice import intents as I


def parsed(text: str) -> I.Intent | None:
    return I.parse(text)


# ── device on / off / toggle ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("phrase", "device"),
    [
        ("включи лампу", "лампу"),
        ("включить лампу", "лампу"),
        ("зажги свет в спальне", "свет в спальне"),
        ("вруби телевизор", "телевизор"),
        ("turn on the desk lamp", "desk lamp"),
        ("switch on the tv", "tv"),
        ("turn the tv on", "tv"),
        ("allume la lampe", "lampe"),
        ("allume l'ampoule", "ampoule"),
        ("mets la lampe en marche", "lampe"),
    ],
)
def test_device_on(phrase, device):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.DEVICE_ON
    assert intent.slots["device"] == device


@pytest.mark.parametrize(
    ("phrase", "device"),
    [
        ("выключи лампу", "лампу"),
        ("отключи телевизор", "телевизор"),
        ("погаси свет", "свет"),
        ("turn off the desk lamp", "desk lamp"),
        ("switch the tv off", "tv"),
        ("éteins la télé", "télé"),
        ("coupe la lampe", "lampe"),
    ],
)
def test_device_off(phrase, device):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.DEVICE_OFF
    assert intent.slots["device"] == device


@pytest.mark.parametrize(
    ("phrase", "device"),
    [
        ("переключи лампу", "лампу"),
        ("toggle the desk lamp", "desk lamp"),
        ("bascule la lampe", "lampe"),
    ],
)
def test_device_toggle(phrase, device):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.DEVICE_TOGGLE
    assert intent.slots["device"] == device


@pytest.mark.parametrize("phrase", ["включи", "turn on", "allume"])
def test_a_bare_on_verb_has_no_device(phrase):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.DEVICE_ON
    assert intent.slots["device"] == ""


@pytest.mark.parametrize("phrase", ["выключи", "turn off", "éteins"])
def test_a_bare_off_verb_has_no_device(phrase):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.DEVICE_OFF
    assert intent.slots["device"] == ""


def test_the_invocation_prefix_is_stripped():
    assert parsed("Алиса, включи лампу").slots["device"] == "лампу"
    assert parsed("alice turn on the lamp").slots["device"] == "lamp"


def test_punctuation_and_case_are_ignored():
    intent = parsed("Включи, лампу!")
    assert intent is not None and intent.slots["device"] == "лампу"


def test_yo_is_normalised_to_ye():
    intent = parsed("зажги ёлку")
    assert intent is not None
    assert intent.slots["device"] == "елку"


def test_a_polite_tail_is_stripped():
    intent = parsed("включи лампу пожалуйста")
    assert intent is not None and intent.slots["device"] == "лампу"


# ── set value ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("phrase", "device", "assignment"),
    [
        ("яркость 40", "", "brightness=40"),
        ("поставь яркость 80", "", "brightness=80"),
        ("поставь лампу на 30 процентов", "лампу", "brightness=30"),
        ("приглуши лампу до 20", "лампу", "brightness=20"),
        ("set the desk lamp to 40", "desk lamp", "brightness=40"),
        ("brightness 40", "", "brightness=40"),
        ("dim the lamp to 10", "lamp", "brightness=10"),
        ("règle la lampe à 40", "lampe", "brightness=40"),
        ("luminosité 40", "", "brightness=40"),
        ("температура 4000", "", "temp=4000"),
        ("поставь цветовую температуру на 3500", "", "temp=3500"),
        ("temperature 5000", "", "temp=5000"),
    ],
)
def test_set_value(phrase, device, assignment):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.SET_VALUE
    assert intent.slots["assignment"] == assignment
    assert intent.slots["device"] == device


@pytest.mark.parametrize("phrase", ["яркость 300", "температура 100"])
def test_a_value_outside_both_ranges_is_marked_invalid(phrase):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.SET_VALUE
    assert intent.slots.get("invalid") == "range"


# ── vacuum ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("phrase", "action"),
    [
        ("запусти пылесос", "start"),
        ("начни уборку", "start"),
        ("пропылесось", "start"),
        ("приостанови пылесос", "pause"),
        ("останови пылесос", "stop"),
        ("стоп пылесос", "stop"),
        ("верни пылесос на базу", "dock"),
        ("поставь пылесос на зарядку", "dock"),
        ("сделай точечную уборку", "spot"),
        ("найди пылесос", "locate"),
        ("start the vacuum", "start"),
        ("dock the vacuum", "dock"),
        ("démarre l'aspirateur", "start"),
        ("retourne l'aspirateur à sa base", "dock"),
    ],
)
def test_vacuum_actions(phrase, action):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.VACUUM
    assert intent.slots["action"] == action


def test_a_bare_vacuum_word_asks_which_action():
    intent = parsed("пылесос")
    assert intent is not None
    assert intent.name == I.VACUUM
    assert intent.slots["action"] == ""


# ── status family ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "phrase",
    ["статус", "что дома", "как дела дома", "проверь дом", "status",
     "home status", "how is the house", "statut", "comment va la maison"],
)
def test_global_status(phrase):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.STATUS


@pytest.mark.parametrize("phrase", ["статус телевизора", "телевизор включен", "is the tv on"])
def test_tv_status(phrase):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.TV


@pytest.mark.parametrize("phrase", ["какие лампы", "свет включен", "show the lamps"])
def test_lights_status(phrase):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.LIGHTS


@pytest.mark.parametrize(
    ("phrase", "name"),
    [
        ("брифинг", I.BRIEF),
        ("сводка", I.BRIEF),
        ("brief me", I.BRIEF),
        ("résumé", I.BRIEF),
        ("устройства", I.DEVICES),
        ("список устройств", I.DEVICES),
        ("devices", I.DEVICES),
        ("appareils", I.DEVICES),
        ("провайдеры", I.PROVIDERS),
        ("что настроено", I.PROVIDERS),
        ("providers", I.PROVIDERS),
        ("intégrations", I.PROVIDERS),
        ("просканируй сеть", I.SCAN),
        ("scan the network", I.SCAN),
        ("scan le réseau", I.SCAN),
    ],
)
def test_read_only_intents(phrase, name):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == name


@pytest.mark.parametrize(("phrase", "name"), [
    ("проверь статус", I.ASK),
    ("check status", I.ASK),
])
def test_ask_extracts_the_query(phrase, name):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == name
    assert intent.slots["query"] in ("статус", "status")


@pytest.mark.parametrize("phrase", ["покажи устройства", "montre les appareils"])
def test_device_directories_beat_the_generic_ask_pattern(phrase):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.DEVICES


@pytest.mark.parametrize("phrase", ["помощь", "что ты умеешь", "help", "aide"])
def test_help(phrase):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.HELP


@pytest.mark.parametrize("phrase", ["стоп", "хватит", "stop", "enough"])
def test_stop(phrase):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.STOP


@pytest.mark.parametrize("phrase", ["отмена", "cancel", "annule"])
def test_cancel(phrase):
    intent = parsed(phrase)
    assert intent is not None
    assert intent.name == I.CANCEL


@pytest.mark.parametrize("phrase", ["", "   ", "не понял", "сделай мне сэндвич",
                                    "make me a sandwich", "42"])
def test_unknown_phrases_return_none(phrase):
    assert parsed(phrase) is None


# ── button payloads ─────────────────────────────────────────────────────────


def test_a_button_payload_selects_a_declared_intent():
    intent = I.parse_button_payload({"intent": "device_on", "device": "лампа"})
    assert intent is not None
    assert intent.name == I.DEVICE_ON
    assert intent.slots == {"device": "лампа"}


def test_a_button_payload_accepts_action_aliases():
    intent = I.parse_button_payload({"intent": "on", "device": "tv"})
    assert intent is not None and intent.name == I.DEVICE_ON


def test_a_button_payload_carries_the_vacuum_action():
    intent = I.parse_button_payload({"intent": "vacuum", "action": "dock"})
    assert intent is not None
    assert intent.slots["action"] == "dock"


def test_a_button_payload_with_an_unknown_intent_is_refused():
    assert I.parse_button_payload({"intent": "delete_everything"}) is None


def test_a_non_object_button_payload_is_refused():
    assert I.parse_button_payload("status") is None
    assert I.parse_button_payload(None) is None


def test_undeclared_button_slots_are_dropped():
    intent = I.parse_button_payload({"intent": "status", "device": "lamp", "evil": "x"})
    assert intent is not None
    assert intent.slots == {}


# ── device phrase helpers and the whitelist ──────────────────────────────────


def test_device_lookup_stems_a_single_russian_word():
    assert I.device_lookup("лампу") == "ламп"
    assert I.device_lookup("lamp") == "lamp"


def test_device_lookup_leaves_a_multi_word_phrase_alone():
    assert I.device_lookup("свет в гостиной") == "свет в гостиной"


def test_clean_device_strips_articles():
    assert I.clean_device("the desk lamp") == "desk lamp"
    assert I.clean_device("la lampe") == "lampe"


@pytest.mark.parametrize(
    ("query", "action"),
    [
        ("статус", I.STATUS),
        ("свет", I.LIGHTS),
        ("телевизор", I.TV),
        ("список устройств", I.DEVICES),
        ("провайдеров", I.PROVIDERS),
        ("сеть", I.SCAN),
        ("дом", I.STATUS),
    ],
)
def test_the_ask_whitelist(query, action):
    assert I.whitelisted_action(query) == action


def test_an_unknown_ask_query_is_not_whitelisted():
    assert I.whitelisted_action("удали все файлы") == ""


def test_every_spec_is_a_declared_intent():
    assert set(I.SPEC_BY_NAME) == set(I.INTENT_NAMES)
    assert set(I.SLOT_NAMES) == set(I.INTENT_NAMES)
