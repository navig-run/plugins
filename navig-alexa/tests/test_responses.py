"""Response builders: SSML escaping, session shape, cards, CanFulfill envelope."""

from __future__ import annotations

from navig_alexa import responses


def test_plain_text_is_escaped_into_valid_ssml():
    speech = responses.output_speech("Turn on the desk & lamp <now>")
    assert speech["type"] == "SSML"
    assert speech["ssml"].startswith("<speak>")
    assert speech["ssml"].endswith("</speak>")
    assert "&amp;" in speech["ssml"]
    assert "&lt;now&gt;" in speech["ssml"]
    assert "<now>" not in speech["ssml"]


def test_speech_always_ends_with_a_full_stop():
    speech = responses.output_speech("hello")
    assert speech["ssml"] == "<speak>hello.</speak>"
    assert responses.output_speech("Already done.")["ssml"] == "<speak>Already done.</speak>"


def test_quotes_are_escaped():
    speech = responses.output_speech("Say 'desk lamp' and \"floor lamp\"")
    assert "&apos;desk lamp&apos;" in speech["ssml"]
    assert "&quot;floor lamp&quot;" in speech["ssml"]


def test_empty_text_speaks_okay_rather_than_an_empty_document():
    assert responses.output_speech("   ")["ssml"] == "<speak>Okay.</speak>"


def test_a_response_can_carry_a_card():
    envelope = responses.response(
        "Turned on the desk lamp.",
        simple_card=responses.card("NAVIG", "desk lamp"),
    )
    body = envelope["response"]
    assert body["card"] == {"type": "Simple", "title": "NAVIG", "content": "desk lamp"}
    assert body["shouldEndSession"] is True
    assert envelope["version"] == "1.0"


def test_ask_keeps_the_session_open_and_carries_a_reprompt():
    envelope = responses.ask("Which device?")
    body = envelope["response"]
    assert body["shouldEndSession"] is False
    assert body["reprompt"]["outputSpeech"]["ssml"].startswith("<speak>")
    assert "Which device?" in body["outputSpeech"]["ssml"]


def test_session_ended_response_is_empty():
    envelope = responses.empty()
    assert envelope == {"version": "1.0", "response": {}}


def test_long_speech_is_truncated_below_the_alexa_limit():
    envelope = responses.response("word " * 3000)
    ssml = envelope["response"]["outputSpeech"]["ssml"]
    assert len(ssml) <= responses.MAX_SPEECH_CHARS + len("<speak></speak>") + 2
    assert ssml.endswith("….</speak>") or ssml.endswith("…</speak>")


def test_can_fulfill_envelope_has_no_speech_and_no_session_fields():
    envelope = responses.can_fulfill_response(
        "yes", {"device": {"canUnderstand": "YES", "canFulfill": "MAYBE"}}
    )
    body = envelope["response"]
    assert "outputSpeech" not in body
    assert "shouldEndSession" not in body
    assert body["canFulfillIntent"]["canFulfill"] == "YES"
    assert body["canFulfillIntent"]["slots"]["device"]["canUnderstand"] == "YES"


def test_card_content_is_collapsed_to_one_line():
    card = responses.card("Title\nwith newline", "line one\nline two")
    assert card["title"] == "Title with newline"
    assert card["content"] == "line one line two"
