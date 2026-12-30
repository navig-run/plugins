"""Home Assistant mapping — services, payloads, state normalization, honest errors."""

from __future__ import annotations

import pytest

from navig_home.errors import NotConfigured
from navig_home.inventory import Device
from navig_home.providers import base, ha
from navig_home.providers.base import ProviderError


def _device(**overrides) -> Device:
    data = {
        "id": "desk-lamp",
        "name": "Desk lamp",
        "kind": "light",
        "provider": "ha",
        "entity_id": "light.desk_lamp",
    }
    data.update(overrides)
    return Device(**data)


@pytest.fixture
def ha_env(monkeypatch):
    monkeypatch.setenv("HA_URL", "http://ha.local:8123/")
    monkeypatch.setenv("HA_TOKEN", "long-lived-token-value")
    return "http://ha.local:8123"


def test_ready_needs_both_url_and_token(monkeypatch):
    state = ha.ready()
    assert state.ready is False
    assert "not configured" in state.detail
    monkeypatch.setenv("HA_URL", "http://ha.local:8123")
    assert ha.ready().ready is False
    monkeypatch.setenv("HA_TOKEN", "token")
    assert ha.ready().ready is True


def test_power_maps_a_light_to_turn_on(ha_env, monkeypatch):
    calls = []
    monkeypatch.setattr(ha, "call_service",
                        lambda domain, service, data: calls.append((domain, service, data)))
    result = ha.power(_device(), True)
    assert calls == [("light", "turn_on", {"entity_id": "light.desk_lamp"})]
    assert result["service"] == "light.turn_on"


def test_power_maps_a_switch_and_a_scene(ha_env, monkeypatch):
    calls = []
    monkeypatch.setattr(ha, "call_service",
                        lambda domain, service, data: calls.append((domain, service, data)))
    ha.power(_device(id="fan", kind="switch", entity_id="switch.fan"), False)
    ha.power(_device(id="movie", kind="scene", entity_id="scene.movie"), True)
    assert calls == [
        ("switch", "turn_off", {"entity_id": "switch.fan"}),
        ("scene", "turn_on", {"entity_id": "scene.movie"}),
    ]


def test_a_scene_cannot_be_turned_off(ha_env):
    with pytest.raises(ProviderError) as excinfo:
        ha.power(_device(id="movie", kind="scene", entity_id="scene.movie"), False)
    assert "one-way" in str(excinfo.value)


def test_toggle_uses_the_generic_toggle_service(ha_env, monkeypatch):
    calls = []
    monkeypatch.setattr(ha, "call_service",
                        lambda domain, service, data: calls.append((domain, service)))
    ha.toggle(_device())
    assert calls == [("homeassistant", "toggle")]


def test_light_attributes_collapse_into_one_service_call(ha_env, monkeypatch):
    calls = []
    monkeypatch.setattr(ha, "call_service",
                        lambda domain, service, data: calls.append((domain, service, data)))
    payload = ha.apply(_device(), {"brightness": 40, "color": "#ff8800",
                                   "color_temp": 2700})
    assert payload["calls"][0]["service"] == "turn_on"
    assert calls == [("light", "turn_on", {
        "entity_id": "light.desk_lamp",
        "brightness_pct": 40,
        "rgb_color": [255, 136, 0],
        "color_temp_kelvin": 2700,
    })]


def test_climate_temperature_and_mode_are_two_calls(ha_env, monkeypatch):
    calls = []
    monkeypatch.setattr(ha, "call_service",
                        lambda domain, service, data: calls.append((domain, service, data)))
    ha.apply(_device(id="ac", kind="climate", entity_id="climate.ac"),
             {"target_temp": 22.5, "mode": "cool", "fan": "auto"})
    assert calls == [
        ("climate", "set_temperature", {"entity_id": "climate.ac", "temperature": 22.5}),
        ("climate", "set_hvac_mode", {"entity_id": "climate.ac", "hvac_mode": "cool"}),
        ("climate", "set_fan_mode", {"entity_id": "climate.ac", "fan_mode": "auto"}),
    ]


def test_humidifier_sets_its_humidity(ha_env, monkeypatch):
    calls = []
    monkeypatch.setattr(ha, "call_service",
                        lambda domain, service, data: calls.append((domain, service, data)))
    ha.apply(_device(id="hum", kind="humidifier", entity_id="humidifier.hum"),
             {"humidity": 55})
    assert calls == [("humidifier", "turn_on",
                      {"entity_id": "humidifier.hum", "humidity": 55})]


def test_media_player_volume(ha_env, monkeypatch):
    calls = []
    monkeypatch.setattr(ha, "call_service",
                        lambda domain, service, data: calls.append((domain, service, data)))
    ha.apply(_device(id="tv", kind="media", entity_id="media_player.tv"), {"volume": 0.3})
    assert calls == [("media_player", "volume_set",
                      {"entity_id": "media_player.tv", "volume_level": 0.3})]


def test_every_vacuum_action_maps_to_its_service():
    assert ha.VACUUM_SERVICES == {
        "start": "vacuum.start",
        "pause": "vacuum.pause",
        "stop": "vacuum.stop",
        "dock": "vacuum.return_to_base",
        "spot": "vacuum.clean_spot",
        "locate": "vacuum.locate",
    }


def test_vacuum_action_calls_the_right_service(ha_env, monkeypatch):
    calls = []
    monkeypatch.setattr(ha, "call_service",
                        lambda domain, service, data: calls.append((domain, service)))
    ha.vacuum_action(_device(id="vac", kind="vacuum", entity_id="vacuum.vac"), "dock")
    assert calls == [("vacuum", "return_to_base")]


def test_an_unknown_vacuum_action_is_a_usage_error(ha_env):
    with pytest.raises(ProviderError) as excinfo:
        ha.vacuum_action(_device(id="vac", kind="vacuum", entity_id="vacuum.vac"), "explode")
    assert "start" in excinfo.value.hint


def test_state_is_normalized(ha_env, monkeypatch):
    monkeypatch.setattr(ha, "request", lambda path, method="GET", body=None: {
        "entity_id": "light.desk_lamp",
        "state": "on",
        "attributes": {"friendly_name": "Desk lamp", "brightness": 127,
                       "color_temp_kelvin": 2700, "rgb_color": [255, 136, 0]},
    })
    state = ha.state(_device())
    assert state["power"] == "on"
    assert state["online"] is True
    attributes = state["attributes"]
    assert attributes["brightness_pct"] == 50
    assert attributes["color_temp_kelvin"] == 2700
    assert attributes["rgb_color"] == [255, 136, 0]


def test_a_mired_colour_temperature_is_converted_to_kelvin(ha_env, monkeypatch):
    payload = {"state": "on", "attributes": {"color_temp": 250}}
    monkeypatch.setattr(ha, "request", lambda *a, **k: payload)
    assert ha.normalize_state(payload)["attributes"]["color_temp_kelvin"] == 4000


def test_an_unavailable_entity_is_not_claimed_online(ha_env, monkeypatch):
    monkeypatch.setattr(ha, "request", lambda *a, **k: {
        "state": "unavailable", "attributes": {}})
    state = ha.state(_device())
    assert state["power"] == "unknown"
    assert state["online"] is False


def test_a_rejected_token_is_an_actionable_error(monkeypatch):
    monkeypatch.setenv("HA_URL", "http://ha.local:8123")
    monkeypatch.setenv("HA_TOKEN", "token")

    def fake_urlopen(request, timeout=10):
        raise base.urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(base.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ProviderError) as excinfo:
        ha.check()
    message = str(excinfo.value)
    assert "rejected the credential" in message
    assert "long-lived" in excinfo.value.hint


def test_a_404_points_at_the_entity_id(monkeypatch):
    def fake_urlopen(request, timeout=10):
        raise base.urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

    monkeypatch.setenv("HA_URL", "http://ha.local:8123")
    monkeypatch.setenv("HA_TOKEN", "token")
    monkeypatch.setattr(base.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ProviderError) as excinfo:
        ha.state(_device(entity_id="light.nope"))
    assert "404" in str(excinfo.value)
    assert "entity" in excinfo.value.hint


def test_calling_without_configuration_is_a_config_error():
    with pytest.raises(NotConfigured) as excinfo:
        ha.check()
    assert "HA_URL" in excinfo.value.hint


def test_unknown_domains_are_refused_before_any_call(ha_env):
    with pytest.raises(ProviderError) as excinfo:
        ha.power(_device(kind="other", entity_id="sensor.thing"), True)
    assert "not controllable" in str(excinfo.value)


def test_invalid_attribute_values_are_refused(ha_env):
    with pytest.raises(ProviderError) as excinfo:
        ha.apply(_device(), {"brightness": 200})
    assert "between 0 and 100" in str(excinfo.value)
