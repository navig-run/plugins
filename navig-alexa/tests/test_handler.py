"""Intent routing: the fixed dispatch table, slot validation, honest fallbacks."""

from __future__ import annotations

import pytest

from navig_alexa.backend import Outcome
from navig_alexa.config import Settings
from navig_alexa.handler import SkillHandler, parse_value
from navig_alexa.intents import INTENT_NAMES
from navig_alexa.testkit import (
    build_can_fulfill_request,
    build_intent_request,
    build_launch_request,
    build_session_ended_request,
)


@pytest.fixture
def backend(fake_backend):
    return fake_backend()


@pytest.fixture
def handler(backend):
    return SkillHandler(backend=backend, settings=Settings())


def _speech(response: dict) -> str:
    return response["response"]["outputSpeech"]["ssml"]


def _intent(handler, name: str, slots: dict[str, str] | None = None) -> dict:
    return handler.handle(build_intent_request(name, slots or {}))


def test_launch_request_keeps_the_session_open(handler):
    response = handler.handle(build_launch_request())
    assert response["response"]["shouldEndSession"] is False
    assert "NAVIG" in _speech(response)
    assert "reprompt" in response["response"]


def test_session_ended_request_gets_an_empty_response(handler):
    assert handler.handle(build_session_ended_request()) == {"version": "1.0", "response": {}}


def test_an_unknown_request_type_is_refused_gracefully(handler):
    response = handler.handle({"version": "1.0", "request": {"type": "System.ExceptionEncountered"}})
    assert response["response"]["shouldEndSession"] is True


def test_the_dispatch_table_covers_exactly_the_declared_intents(handler):
    assert set(handler._dispatch) == set(INTENT_NAMES)


def test_turning_a_device_on_passes_the_name_as_one_argv_element(handler, backend):
    response = _intent(handler, "DeviceOnIntent", {"device": "desk lamp"})
    assert backend.calls == [("device", "on", "desk lamp")]
    assert "desk lamp" in _speech(response)
    assert response["response"]["shouldEndSession"] is True


@pytest.mark.parametrize(
    ("intent", "action"),
    [
        ("DeviceOnIntent", "on"),
        ("DeviceOffIntent", "off"),
        ("DeviceToggleIntent", "toggle"),
    ],
)
def test_device_intents_route_to_the_right_action(handler, backend, intent, action):
    _intent(handler, intent, {"device": "floor lamp"})
    assert backend.calls == [("device", action, "floor lamp")]


def test_a_missing_device_asks_instead_of_acting(handler, backend):
    response = _intent(handler, "DeviceOnIntent")
    assert backend.calls == []
    assert response["response"]["shouldEndSession"] is False
    assert "Which device" in _speech(response)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("40", ("brightness", 40)),
        ("0", ("brightness", 0)),
        ("100", ("brightness", 100)),
        ("3000", ("temperature", 3000)),
        ("9000", ("temperature", 9000)),
        ("12000", ("temperature", 9000)),
        ("150", None),
        ("abc", None),
        ("-5", None),
        ("", None),
    ],
)
def test_set_value_parses_and_clamps(raw, expected):
    assert parse_value(raw) == expected


def test_set_value_dispatches_brightness(handler, backend):
    response = _intent(handler, "SetValueIntent", {"device": "desk lamp", "value": "40"})
    assert backend.calls == [("set_value", "desk lamp", "brightness=40")]
    assert "40" in _speech(response)


def test_set_value_dispatches_temperature(handler, backend):
    _intent(handler, "SetValueIntent", {"device": "desk lamp", "value": "3000"})
    assert backend.calls == [("set_value", "desk lamp", "temp=3000")]


def test_an_impossible_value_asks_for_a_valid_one(handler, backend):
    response = _intent(handler, "SetValueIntent", {"device": "desk lamp", "value": "150"})
    assert backend.calls == []
    assert response["response"]["shouldEndSession"] is False
    assert "2000" in _speech(response)


def test_vacuum_actions_are_normalised(handler, backend):
    _intent(handler, "VacuumIntent", {"action": "dock"})
    assert backend.calls == [("vacuum", "dock", "")]
    backend.calls.clear()
    _intent(handler, "VacuumIntent", {"action": "spot clean", "device": "robot vacuum"})
    assert backend.calls == [("vacuum", "spot", "robot vacuum")]


def test_a_missing_vacuum_action_asks(handler, backend):
    response = _intent(handler, "VacuumIntent")
    assert backend.calls == []
    assert "start, pause, stop, dock" in _speech(response)


def test_an_unknown_vacuum_action_is_refused(handler, backend):
    response = _intent(handler, "VacuumIntent", {"action": "explode"})
    assert backend.calls == []
    assert "know how to explode" in _speech(response)


def test_status_and_brief_read_the_backend(handler, backend):
    backend.outcomes["status"] = Outcome(True, "Home: 4 devices.", title="NAVIG home status")
    response = _intent(handler, "StatusIntent")
    assert _speech(response) == "<speak>Home: 4 devices.</speak>"
    assert response["response"]["card"]["title"] == "NAVIG home status"
    _intent(handler, "BriefIntent")
    assert ("brief",) in backend.calls


def test_ask_navig_accepts_only_whitelisted_queries(handler, backend):
    _intent(handler, "AskNavigIntent", {"query": "status"})
    assert backend.calls == [("ask", "status")]
    backend.calls.clear()
    _intent(handler, "AskNavigIntent", {"query": "the devices"})
    assert backend.calls == [("ask", "devices")]


@pytest.mark.parametrize(
    "query",
    ["delete my files", "turn off the router", "run rm -rf /", ""],
)
def test_ask_navig_refuses_anything_not_whitelisted(handler, backend, query):
    response = _intent(handler, "AskNavigIntent", {"query": query})
    assert backend.calls == []
    assert response["response"]["shouldEndSession"] is False
    assert "arbitrary commands" in _speech(response)


def test_a_backend_failure_is_spoken_verbatim_and_ends_the_session(handler, backend):
    backend.outcomes["device"] = Outcome(False, "No such device.", detail="navig home: unknown")
    response = _intent(handler, "DeviceOnIntent", {"device": "attic"})
    assert response["response"]["shouldEndSession"] is True
    assert _speech(response) == "<speak>No such device.</speak>"
    assert response["response"]["card"]["content"] == "navig home: unknown"


def test_help_lists_the_capabilities(handler):
    response = _intent(handler, "AMAZON.HelpIntent")
    assert response["response"]["shouldEndSession"] is False
    assert "turn devices on" in _speech(response)


@pytest.mark.parametrize("intent", ["AMAZON.StopIntent", "AMAZON.CancelIntent"])
def test_stop_and_cancel_end_the_session(handler, backend, intent):
    response = _intent(handler, intent)
    assert response["response"]["shouldEndSession"] is True
    assert backend.calls == []


def test_fallback_asks_for_a_command_again(handler):
    response = _intent(handler, "AMAZON.FallbackIntent")
    assert response["response"]["shouldEndSession"] is False
    assert "catch that" in _speech(response)


def test_an_unknown_intent_name_falls_back_without_acting(handler, backend):
    response = _intent(handler, "DeleteEverythingIntent", {"device": "desk lamp"})
    assert backend.calls == []
    assert response["response"]["shouldEndSession"] is False


def test_a_malformed_request_gets_an_answer(handler):
    response = handler.handle({})
    assert response["response"]["shouldEndSession"] is True


def test_can_fulfill_understands_a_device_intent(handler):
    response = handler.handle(
        build_can_fulfill_request("DeviceOnIntent", {"device": "desk lamp"})
    )
    answer = response["response"]["canFulfillIntent"]
    assert answer["canFulfill"] == "YES"
    assert answer["slots"]["device"] == {"canUnderstand": "YES", "canFulfill": "MAYBE"}
    assert "outputSpeech" not in response["response"]


def test_can_fulfill_refuses_an_unknown_intent(handler):
    response = handler.handle(build_can_fulfill_request("DeleteEverythingIntent", {}))
    assert response["response"]["canFulfillIntent"]["canFulfill"] == "NO"


def test_can_fulfill_refuses_an_unknown_vacuum_action(handler):
    response = handler.handle(build_can_fulfill_request("VacuumIntent", {"action": "explode"}))
    answer = response["response"]["canFulfillIntent"]
    assert answer["slots"]["action"]["canFulfill"] == "NO"
    assert answer["canFulfill"] == "NO"
