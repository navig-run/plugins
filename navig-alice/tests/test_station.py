"""api.iot.yandex.net: exact payloads, action results, device resolution, token safety."""

from __future__ import annotations

import json

import pytest

from navig_alice.config import Settings
from navig_alice.station import (
    MAX_QUASAR_TEXT,
    ON_OFF_TYPE,
    QUASAR_SERVER_ACTION_TYPE,
    QUASAR_TTS_TYPE,
    RANGE_TYPE,
    ActionResult,
    StationClient,
    StationError,
    actions_payload,
    auth_headers,
    clip_quasar_text,
    command_payload,
    client_from_settings,
    is_speaker,
    normalize_device,
    parse_action_result,
    range_payload,
    resolve_device,
    speak_payload,
    switch_payload,
)

TOKEN = "y0_AgAAAA-test-token-value"
BASE = "https://api.iot.yandex.net/v1.0"


class FakeTransport:
    """Records each request and returns a scripted response."""

    def __init__(self, responses: dict[str, tuple[int, str]] | None = None,
                 default: tuple[int, str] = (200, '{"status": "ok"}')) -> None:
        self.responses = dict(responses or {})
        self.default = default
        self.calls: list[tuple[str, str, dict | None, dict]] = []

    def __call__(self, method: str, url: str, body: dict | None,
                 headers: dict) -> tuple[int, str]:
        self.calls.append((method, url, body, headers))
        key = url[len(BASE) + 1:] if url.startswith(BASE + "/") else url
        return self.responses.get(key, self.default)


# ── headers and payload builders ────────────────────────────────────────────


def test_auth_headers_use_the_documented_bearer_scheme():
    headers = auth_headers(TOKEN)
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Content-Type"] == "application/json"


def test_switch_payload_is_the_documented_device_actions_body():
    assert switch_payload("lamp-1", True) == {
        "devices": [{
            "id": "lamp-1",
            "actions": [{"type": ON_OFF_TYPE,
                         "state": {"instance": "on", "value": True}}],
        }]
    }
    assert switch_payload("lamp-1", False)["devices"][0]["actions"][0]["state"]["value"] is False


def test_range_payload_carries_the_instance_and_value():
    body = range_payload("lamp-1", "brightness", 40)
    action = body["devices"][0]["actions"][0]
    assert action["type"] == RANGE_TYPE
    assert action["state"] == {"instance": "brightness", "value": 40}


def test_speak_payload_is_the_quasar_tts_shape():
    body = speak_payload("station-1", "Привет, я NAVIG")
    action = body["devices"][0]["actions"][0]
    assert body["devices"][0]["id"] == "station-1"
    assert action["type"] == QUASAR_TTS_TYPE == "devices.capabilities.quasar"
    assert action["state"] == {"instance": "tts", "value": {"text": "Привет, я NAVIG"}}


def test_command_payload_is_the_quasar_server_action_shape():
    body = command_payload("station-1", "включи свет")
    action = body["devices"][0]["actions"][0]
    assert action["type"] == QUASAR_SERVER_ACTION_TYPE
    assert action["type"] == "devices.capabilities.quasar.server_action"
    assert action["state"] == {"instance": "text_action", "value": "включи свет"}


def test_quasar_text_is_clipped_to_the_model_limit():
    long_text = "x" * 300
    assert len(clip_quasar_text(long_text)) == MAX_QUASAR_TEXT == 100
    assert speak_payload("s", long_text)["devices"][0]["actions"][0]["state"]["value"][
        "text"
    ] == "x" * 100
    assert command_payload("s", long_text)["devices"][0]["actions"][0]["state"]["value"] == (
        "x" * 100
    )


def test_quasar_text_is_one_line():
    assert clip_quasar_text("  a\n b  ") == "a b"


def test_actions_payload_wraps_one_device():
    body = actions_payload("d1", [])
    assert body == {"devices": [{"id": "d1", "actions": []}]}


# ── action result parsing ───────────────────────────────────────────────────


def test_a_done_action_result_is_success():
    payload = {
        "status": "ok",
        "request_id": "r1",
        "devices": [{"id": "d1", "capabilities": [{
            "type": ON_OFF_TYPE,
            "state": {"instance": "on", "action_result": {"status": "DONE"}},
        }]}],
    }
    result = parse_action_result(payload)
    assert result.ok is True
    assert result.status == "DONE"
    assert result.request_id == "r1"


def test_an_error_action_result_carries_the_error():
    payload = {
        "status": "ok",
        "devices": [{"capabilities": [{
            "state": {"action_result": {"status": "ERROR", "error_code": "DEVICE_OFFLINE",
                                        "error_message": "device is offline"}},
        }]}],
    }
    result = parse_action_result(payload)
    assert result.ok is False
    assert result.error_code == "DEVICE_OFFLINE"
    assert result.error_message == "device is offline"


def test_an_envelope_error_is_a_failure():
    result = parse_action_result({"status": "error", "message": "Устройства не найдены"})
    assert result.ok is False
    assert "не найдены" in result.error_message


def test_a_response_without_action_results_is_success_when_the_envelope_is_ok():
    assert parse_action_result({"status": "ok"}).ok is True


def test_a_non_object_payload_is_a_failure():
    assert parse_action_result(None).ok is False


def test_several_results_fail_if_any_failed():
    payload = {"status": "ok", "devices": [{
        "capabilities": [
            {"state": {"action_result": {"status": "DONE"}}},
            {"state": {"action_result": {"status": "ERROR", "error_message": "nope"}}},
        ],
    }]}
    result = parse_action_result(payload)
    assert result.ok is False and result.error_message == "nope"


# ── devices and resolution ──────────────────────────────────────────────────


def test_normalize_device_maps_room_and_capabilities():
    raw = {
        "id": "d1", "name": "Лампа", "aliases": ["lamp"], "type": "devices.types.light",
        "room": "r1", "online": True,
        "capabilities": [{"type": "devices.capabilities.on_off",
                          "state": {"instance": "on", "value": True}}],
        "properties": [{"type": "devices.properties.float",
                        "state": {"instance": "temperature", "value": 21}}],
    }
    device = normalize_device(raw, {"r1": "Спальня"})
    assert device["room"] == "Спальня"
    assert device["online"] is True
    assert device["capabilities"][0]["state"]["value"] is True
    assert device["properties"][0]["state"]["instance"] == "temperature"


def test_is_speaker_recognises_types_and_quasar_capabilities():
    assert is_speaker({"type": "devices.types.smart_speaker.yandex.station"}) is True
    assert is_speaker({"type": "devices.types.light",
                       "capabilities": [{"type": "devices.capabilities.quasar"}]}) is True
    assert is_speaker({"type": "devices.types.light", "capabilities": []}) is False


DEVICES = [
    {"id": "station-1", "name": "Станция", "aliases": ["station"],
     "type": "devices.types.smart_speaker.yandex.station", "capabilities": []},
    {"id": "lamp-1", "name": "Лампа", "aliases": ["desk lamp"],
     "type": "devices.types.light", "capabilities": []},
    {"id": "lamp-2", "name": "Лампа 2", "aliases": [], "type": "devices.types.light",
     "capabilities": []},
]


@pytest.mark.parametrize("target", ["lamp-1", "Лампа", "desk lamp"])
def test_resolve_device_accepts_id_name_and_alias(target):
    assert resolve_device(target, DEVICES)["id"] == "lamp-1"


def test_resolve_device_accepts_a_unique_substring():
    assert resolve_device("station", DEVICES)["id"] == "station-1"


def test_resolve_device_prefers_an_exact_name_over_its_prefix():
    assert resolve_device("лампа", DEVICES)["id"] == "lamp-1"


def test_resolve_device_reports_an_ambiguous_match():
    with pytest.raises(StationError) as info:
        resolve_device("лам", DEVICES)
    assert "matches" in str(info.value)


def test_resolve_device_reports_an_unknown_name():
    with pytest.raises(StationError) as info:
        resolve_device("нет такого", DEVICES)
    assert "no device matches" in str(info.value)


def test_resolve_device_requires_a_name():
    with pytest.raises(StationError):
        resolve_device("", DEVICES)


# ── the client (fake transport, no network) ─────────────────────────────────


def test_user_info_normalises_and_caches_devices():
    payload = {
        "status": "ok",
        "rooms": [{"id": "r1", "name": "Спальня"}],
        "devices": [DEVICES[1] | {"room": "r1", "online": True}],
    }
    transport = FakeTransport(default=(200, json.dumps(payload)))
    client = StationClient(TOKEN, transport=transport)
    devices = client.devices()
    assert devices[0]["room"] == "Спальня"
    client.devices()
    assert len(transport.calls) == 1


def test_device_detail_is_fetched_by_id():
    payload = {"status": "ok", "devices": [DEVICES[1] | {"online": True}]}
    transport = FakeTransport({"devices/lamp-1": (200, json.dumps(payload))})
    client = StationClient(TOKEN, transport=transport)
    assert client.device("lamp-1")["id"] == "lamp-1"
    assert transport.calls[0][:2] == ("GET", f"{BASE}/devices/lamp-1")


def test_set_on_off_posts_the_documented_body_with_a_bearer_token():
    transport = FakeTransport()
    client = StationClient(TOKEN, transport=transport)
    result = client.set_on_off("lamp-1", True)
    assert result.ok is True
    method, url, body, headers = transport.calls[0]
    assert (method, url) == ("POST", f"{BASE}/devices/actions")
    assert body == switch_payload("lamp-1", True)
    assert headers["Authorization"] == f"Bearer {TOKEN}"


def test_speak_sends_the_quasar_tts_action():
    transport = FakeTransport()
    client = StationClient(TOKEN, transport=transport)
    client.speak("station-1", "привет")
    assert transport.calls[0][2] == speak_payload("station-1", "привет")


def test_command_sends_the_quasar_server_action():
    transport = FakeTransport()
    client = StationClient(TOKEN, transport=transport)
    client.command("station-1", "включи свет")
    assert transport.calls[0][2] == command_payload("station-1", "включи свет")


def test_find_speaker_picks_the_first_speaker():
    payload = {"status": "ok", "devices": DEVICES}
    client = StationClient(TOKEN, transport=FakeTransport(default=(200, json.dumps(payload))))
    assert client.find_speaker()["id"] == "station-1"
    assert client.find_speaker("Станция")["id"] == "station-1"


def test_find_speaker_without_any_speaker_is_actionable():
    payload = {"status": "ok", "devices": [DEVICES[1]]}
    client = StationClient(TOKEN, transport=FakeTransport(default=(200, json.dumps(payload))))
    with pytest.raises(StationError) as info:
        client.find_speaker()
    assert "Station" in str(info.value)


def test_an_401_maps_to_a_token_error_without_echoing_the_token():
    client = StationClient(TOKEN, transport=FakeTransport(default=(401, "{}")))
    with pytest.raises(StationError) as info:
        client.set_on_off("lamp-1", True)
    message = str(info.value)
    assert "401" in message and "token" in message
    assert TOKEN not in message


def test_a_403_maps_to_a_scope_error():
    client = StationClient(TOKEN, transport=FakeTransport(default=(403, "{}")))
    with pytest.raises(StationError):
        client.set_on_off("lamp-1", True)


def test_a_429_maps_to_a_rate_limit_error():
    client = StationClient(TOKEN, transport=FakeTransport(default=(429, "{}")))
    with pytest.raises(StationError) as info:
        client.set_on_off("lamp-1", True)
    assert "rate" in str(info.value).lower()


def test_a_500_maps_to_a_generic_error():
    client = StationClient(TOKEN, transport=FakeTransport(default=(500, '{"message": "boom"}')))
    with pytest.raises(StationError) as info:
        client.set_on_off("lamp-1", True)
    assert "500" in str(info.value) and "boom" in str(info.value)


def test_a_non_json_response_is_an_error():
    client = StationClient(TOKEN, transport=FakeTransport(default=(200, "<html>")))
    with pytest.raises(StationError):
        client.set_on_off("lamp-1", True)


def test_an_unreachable_host_is_an_error_without_the_token():
    def transport(method, url, body, headers):
        raise OSError("no route to host")

    client = StationClient(TOKEN, transport=transport)
    with pytest.raises(StationError) as info:
        client.set_on_off("lamp-1", True)
    assert TOKEN not in str(info.value)


def test_the_base_url_is_honoured():
    transport = FakeTransport()
    client = StationClient(TOKEN, base_url="https://example.test/v1.0/", transport=transport)
    client.set_on_off("lamp-1", True)
    assert transport.calls[0][1] == "https://example.test/v1.0/devices/actions"


def test_an_empty_speech_text_is_refused_before_a_request():
    transport = FakeTransport()
    client = StationClient(TOKEN, transport=transport)
    with pytest.raises(StationError):
        client.speak("station-1", "   ")
    assert transport.calls == []


# ── client construction ─────────────────────────────────────────────────────


def test_client_from_settings_refuses_without_a_token():
    with pytest.raises(StationError) as info:
        client_from_settings(Settings())
    message = str(info.value)
    assert "YANDEX_IOT_TOKEN" in message
    assert "yandex.iot_token" in message


def test_client_from_settings_uses_the_config_token():
    client = client_from_settings(Settings(iot_token=TOKEN))
    assert isinstance(client, StationClient)


def test_an_action_result_is_serialisable_for_json_output():
    payload = {"status": "ok", "devices": [{"capabilities": [
        {"state": {"action_result": {"status": "DONE"}}}]}]}
    result = parse_action_result(payload)
    assert isinstance(result, ActionResult)
    assert result.status == "DONE"
