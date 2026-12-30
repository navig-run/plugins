"""The Yandex Dialogs request parser and response contract."""

from __future__ import annotations

import pytest

from navig_alice import protocol
from navig_alice.testkit import build_button_request, build_request


# ── request parsing ──────────────────────────────────────────────────────────


def test_parse_a_simple_utterance():
    request = protocol.parse_request(build_request("включи лампу"))
    assert request.type == "SimpleUtterance"
    assert request.command == "включи лампу"
    assert request.text == "включи лампу"
    assert request.new_session is True
    assert request.has_screen is True
    assert request.tokens == ("включи", "лампу")
    assert request.locale == "ru-RU"
    assert request.timezone == "Europe/Moscow"


def test_parse_keeps_both_command_and_original_utterance():
    request = protocol.parse_request(build_request("включи лампу", original_utterance="Включи лампу."))
    assert request.command == "включи лампу"
    assert request.original_utterance == "Включи лампу."


def test_parse_a_button_pressed_with_an_object_payload():
    request = protocol.parse_request(build_button_request({"intent": "status"}))
    assert request.type == "ButtonPressed"
    assert request.payload == {"intent": "status"}


def test_parse_a_button_pressed_with_a_json_string_payload():
    request = protocol.parse_request(
        build_button_request({}) | {"request": {"type": "ButtonPressed",
                                               "payload": '{"intent": "help"}'}}
    )
    assert request.payload == {"intent": "help"}


def test_parse_a_payload_that_is_not_an_object_becomes_empty():
    request = protocol.parse_request(
        build_request("x") | {"request": {"type": "SimpleUtterance", "payload": ["nope"]}}
    )
    assert request.payload == {}


def test_missing_meta_state_and_nlu_are_tolerated():
    body = build_request("статус")
    body.pop("meta")
    body.pop("state")
    body["request"].pop("nlu")
    request = protocol.parse_request(body)
    assert request.locale == ""
    assert request.state == {}
    assert request.tokens == ()


def test_non_object_body_is_a_protocol_error():
    with pytest.raises(protocol.ProtocolError):
        protocol.parse_request([])


def test_missing_request_is_a_protocol_error():
    with pytest.raises(protocol.ProtocolError) as info:
        protocol.parse_request({"session": {}})
    assert info.value.field_name == "request"


@pytest.mark.parametrize("body", [{"request": {}}, {"request": {"type": 7}}])
def test_missing_or_non_string_type_is_a_protocol_error(body):
    with pytest.raises(protocol.ProtocolError):
        protocol.parse_request(body)


def test_an_unsupported_request_type_is_a_protocol_error():
    with pytest.raises(protocol.ProtocolError):
        protocol.parse_request(build_request("x", request_type="AudioPlayer.PlaybackStarted"))


@pytest.mark.parametrize("command", ["ping", "PING", " ping "])
def test_ping_is_detected_case_insensitively(command):
    body = build_request(command, original_utterance=command)
    assert protocol.parse_request(body).is_ping is True


def test_a_normal_phrase_is_not_ping():
    assert protocol.parse_request(build_request("привет")).is_ping is False


def test_session_accessors_read_the_documented_fields():
    body = build_request("x", skill_id="skill-1", user_id="user-1",
                         application_id="app-1", access_token="token-1")
    request = protocol.parse_request(body)
    assert request.skill_id == "skill-1"
    assert request.user_id == "user-1"
    assert request.application_id == "app-1"
    assert request.access_token == "token-1"
    assert request.session_id
    assert request.message_id == 0


def test_session_state_and_user_state_sections_are_exposed():
    body = build_request("x", state={"session": {"a": 1}, "user": {"b": 2}})
    request = protocol.parse_request(body)
    assert request.session_state == {"a": 1}
    assert request.user_state == {"b": 2}


# ── response builders ────────────────────────────────────────────────────────


def test_a_minimal_response_is_valid():
    response = protocol.response("Включил лампу.")
    assert response["version"] == "1.0"
    assert response["response"]["text"] == "Включил лампу."
    assert response["response"]["end_session"] is True
    assert protocol.validate_response(response) == []


def test_response_truncates_text_and_tts_to_the_documented_limit():
    response = protocol.response("x" * 5000, tts="y" * 5000)
    assert len(response["response"]["text"]) <= protocol.MAX_TEXT_CHARS
    assert len(response["response"]["tts"]) <= protocol.MAX_TTS_CHARS
    assert protocol.validate_response(response) == []


def test_response_includes_only_the_state_sections_it_is_given():
    response = protocol.response(
        "ok", session_state={"v": 1}, user_state_update={"u": 1},
        application_state={"a": 1}, analytics_data=protocol.analytics(
            protocol.analytics_event("e", {"k": "v"})
        ),
    )
    assert response["session_state"] == {"v": 1}
    assert response["user_state_update"] == {"u": 1}
    assert response["application_state"] == {"a": 1}
    assert response["analytics"]["events"][0]["name"] == "e"
    assert protocol.validate_response(response) == []


def test_a_missing_user_state_section_is_not_emitted():
    response = protocol.response("ok", session_state={"v": 1})
    assert "user_state_update" not in response


def test_tts_is_omitted_when_not_provided():
    assert "tts" not in protocol.response("ok")["response"]


def test_tts_from_text_neutralises_markup_characters():
    tts = protocol.tts_from_text("say <break/> & stop")
    assert "<" not in tts and ">" not in tts and "&" not in tts
    assert tts == "say break/ stop"


def test_one_line_collapses_whitespace():
    assert protocol.one_line("  a\n b\tc ") == "a b c"


def test_truncate_prefers_a_word_boundary():
    assert protocol.truncate("one two three", 8) == "one two…"


# ── buttons ──────────────────────────────────────────────────────────────────


def test_button_carries_title_payload_and_hide():
    item = protocol.button("Статус дома", payload={"intent": "status"}, hide=False)
    assert item == {"title": "Статус дома", "payload": {"intent": "status"}, "hide": False}


def test_button_title_is_truncated_to_64_characters():
    item = protocol.button("т" * 200)
    assert len(item["title"]) <= protocol.MAX_BUTTON_TITLE
    assert protocol.validate_response(protocol.response("ok", buttons=[item])) == []


def test_suggestions_are_payload_less_buttons():
    items = protocol.suggestions("Один", "Два", "")
    assert [item["title"] for item in items] == ["Один", "Два"]
    assert all("payload" not in item for item in items)


def test_normalise_buttons_drops_invalid_entries_and_caps_the_count():
    raw = [{"title": f"b{index}"} for index in range(9)] + ["nope", {"title": ""}]
    items = protocol.normalise_buttons(raw)
    assert len(items) == protocol.MAX_BUTTONS
    assert all(item["title"].startswith("b") for item in items)


def test_an_oversized_button_payload_is_dropped():
    big = {"payload": {"blob": "x" * (protocol.MAX_PAYLOAD_BYTES + 10)}}
    items = protocol.normalise_buttons([{"title": "big", **big}])
    assert "payload" not in items[0]


def test_a_button_url_is_kept_and_bounded():
    items = protocol.normalise_buttons([{"title": "site", "url": "https://navig.run"}])
    assert items[0]["url"] == "https://navig.run"


# ── analytics ────────────────────────────────────────────────────────────────


def test_analytics_event_has_a_name_and_optional_value():
    event = protocol.analytics_event("alice_intent", {"intent": "status"})
    assert event == {"name": "alice_intent", "value": {"intent": "status"}}
    assert protocol.analytics_event("x") == {"name": "x"}


def test_analytics_caps_the_event_count():
    events = [protocol.analytics_event(f"e{index}") for index in range(50)]
    assert len(protocol.analytics(*events)["events"]) == protocol.MAX_ANALYTICS_EVENTS


# ── validation ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (lambda doc: doc.update(version="2.0"), "version"),
        (lambda doc: doc.pop("response"), "response must be an object"),
        (lambda doc: doc["response"].update(end_session="yes"), "end_session"),
        (lambda doc: doc["response"].update(text=5), "response.text"),
        (lambda doc: doc["response"].update(tts=5), "response.tts"),
        (lambda doc: doc["response"].update(buttons={}), "buttons must be a list"),
        (lambda doc: doc.update(analytics=[]), "analytics must be an object"),
        (lambda doc: doc.update(session_state=[]), "session_state must be an object"),
    ],
)
def test_validate_response_catches_a_broken_envelope(mutate, fragment):
    document = protocol.response("ok", session_state={"v": 1},
                                 analytics_data=protocol.analytics(
                                     protocol.analytics_event("e")))
    mutate(document)
    problems = protocol.validate_response(document)
    assert any(fragment in problem for problem in problems), problems


def test_validate_response_reports_a_bad_analytics_event():
    document = protocol.response("ok", analytics_data={"events": [{}]})
    problems = protocol.validate_response(document)
    assert any("analytics event" in problem for problem in problems)


def test_validate_response_accepts_the_task_era_user_state_key():
    document = protocol.response("ok")
    document["user_state"] = {"x": 1}
    assert protocol.validate_response(document) == []


def test_validate_response_rejects_a_non_object_button():
    document = protocol.response("ok")
    document["response"]["buttons"] = ["nope"]
    assert any("button 0" in problem for problem in protocol.validate_response(document))
