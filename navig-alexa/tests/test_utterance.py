"""Local utterance matching used by ``navig alexa test`` (development tool, not security)."""

from __future__ import annotations

import pytest

from navig_alexa.intents import INTENT_SPECS, normalise_vacuum_action
from navig_alexa.utterance import describe, parse, strip_invocation


@pytest.mark.parametrize(
    ("utterance", "intent", "slots"),
    [
        ("turn on the desk lamp", "DeviceOnIntent", {"device": "desk lamp"}),
        ("turn the floor lamp on", "DeviceOnIntent", {"device": "floor lamp"}),
        ("switch off the office light", "DeviceOffIntent", {"device": "office light"}),
        ("toggle the desk lamp", "DeviceToggleIntent", {"device": "desk lamp"}),
        (
            "set the desk lamp to 40",
            "SetValueIntent",
            {"device": "desk lamp", "value": "40"},
        ),
        (
            "set the office light to 3000",
            "SetValueIntent",
            {"device": "office light", "value": "3000"},
        ),
        ("start the vacuum", "VacuumIntent", {"action": "start"}),
        ("dock the vacuum", "VacuumIntent", {"action": "dock"}),
        ("spot clean the vacuum", "VacuumIntent", {"action": "spot"}),
        ("stop the vacuum", "VacuumIntent", {"action": "stop"}),
        ("status", "StatusIntent", {}),
        ("check the status", "StatusIntent", {}),
        ("what's the status", "StatusIntent", {}),
        ("brief", "BriefIntent", {}),
        ("give me the brief", "BriefIntent", {}),
        ("to check status", "AskNavigIntent", {"query": "status"}),
        ("look up devices", "AskNavigIntent", {"query": "devices"}),
        ("help", "AMAZON.HelpIntent", {}),
        ("stop", "AMAZON.StopIntent", {}),
        ("cancel", "AMAZON.CancelIntent", {}),
    ],
)
def test_utterances_map_to_the_right_intent(utterance, intent, slots):
    parsed = parse(utterance)
    assert parsed is not None, utterance
    assert parsed.intent == intent
    assert parsed.slots == slots


@pytest.mark.parametrize(
    "utterance",
    [
        "ask NAVIG to turn on the desk lamp",
        "Alexa, ask NAVIG to turn on the desk lamp",
        "Alexa, tell NAVIG to turn on the desk lamp",
    ],
)
def test_the_invocation_prefix_is_stripped(utterance):
    parsed = parse(utterance)
    assert parsed is not None
    assert parsed.intent == "DeviceOnIntent"
    assert parsed.slots["device"] == "desk lamp"


def test_an_unknown_utterance_does_not_match():
    assert parse("make me a sandwich") is None
    assert parse("") is None


def test_vacuum_synonyms_normalise():
    assert normalise_vacuum_action("spot clean") == "spot"
    assert normalise_vacuum_action("go home") == "dock"
    assert normalise_vacuum_action("DOCK") == "dock"
    assert normalise_vacuum_action("explode") == ""


def test_strip_invocation_leaves_plain_text_alone():
    assert strip_invocation("turn on the desk lamp") == "turn on the desk lamp"
    assert strip_invocation("Alexa, ask NAVIG to turn on the desk lamp") == (
        "to turn on the desk lamp"
    )


def test_every_custom_intent_has_a_locally_matchable_sample():
    """The model and the local matcher must not drift apart."""
    substitutions = {
        "device": "desk lamp",
        "value": "40",
        "action": "start",
        "query": "devices",
    }
    for spec in INTENT_SPECS:
        if not spec.samples:
            continue
        matched = False
        for sample in spec.samples:
            utterance = sample
            for name, value in substitutions.items():
                utterance = utterance.replace(f"{{{name}}}", value)
            parsed = parse(utterance)
            if parsed is not None and parsed.intent == spec.name:
                matched = True
                break
        assert matched, f"no sample of {spec.name} round-trips through the local matcher"


def test_describe_is_human_readable():
    parsed = parse("turn on the desk lamp")
    assert describe(parsed) == "DeviceOnIntent (device='desk lamp')"
    assert "no local match" in describe(None)
