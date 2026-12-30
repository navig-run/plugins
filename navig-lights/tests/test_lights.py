"""navig-lights: LAN protocol, cloud and HA payloads, target resolution — no devices needed."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_lights import providers as P
from navig_lights.commands.lights import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def no_side_effects(monkeypatch):
    for name in ("NAVIG_GOVEE_API_KEY", "GOVEE_API_KEY", "HA_URL", "HA_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(P, "_config_value", lambda key: "")
    return None


def test_the_scan_packet_is_the_govee_scan():
    payload = json.loads(P.scan_packet())
    assert payload["msg"]["cmd"] == "scan"
    assert payload["msg"]["data"]["account_topic"] == "reserve"


def test_lan_turn_sends_the_documented_command(monkeypatch):
    sent = {}
    monkeypatch.setattr(P, "_udp_send", lambda ip, message, timeout=2.0: sent.update(ip=ip, msg=message))
    P.lan_turn("192.0.2.10", True)
    assert sent["ip"] == "192.0.2.10"
    assert sent["msg"] == {"msg": {"cmd": "turn", "data": {"value": 1}}}


def test_lan_brightness_is_clamped(monkeypatch):
    sent = {}
    monkeypatch.setattr(P, "_udp_send", lambda ip, message, timeout=2.0: sent.update(msg=message))
    P.lan_brightness("10.0.0.2", 140)
    assert sent["msg"]["msg"]["data"]["value"] == 100


def test_lan_colour_packet():
    sent = {}
    import navig_lights.providers as providers

    original = providers._udp_send
    providers._udp_send = lambda ip, message, timeout=2.0: sent.update(msg=message)
    try:
        P.lan_color("10.0.0.2", 255, 136, 0)
    finally:
        providers._udp_send = original
    data = sent["msg"]["msg"]["data"]
    assert data["color"] == {"r": 255, "g": 136, "b": 0}
    assert data["colorTemInKelvin"] == 0


def test_hex_colours_are_parsed_and_expanded():
    assert P.parse_hex_color("#ff8800") == (255, 136, 0)
    assert P.parse_hex_color("f80") == (255, 136, 0)


def test_a_bad_colour_is_actionable():
    with pytest.raises(P.LightsError) as excinfo:
        P.parse_hex_color("not-a-colour")
    assert "#rrggbb" in excinfo.value.hint


def test_targets_resolve_by_key_ip_name_and_substring():
    devices = [
        P.Device(key="lan:192.0.2.10", name="Desk", ip="192.0.2.10"),
        P.Device(key="lan:192.0.2.11", name="Floor lamp", ip="192.0.2.11"),
    ]
    assert P.resolve("lan:192.0.2.10", devices).name == "Desk"
    assert P.resolve("192.0.2.10", devices).name == "Desk"
    assert P.resolve("desk", devices).name == "Desk"
    assert P.resolve("floor", devices).name == "Floor lamp"


def test_an_ambiguous_target_lists_the_matches():
    devices = [P.Device(key="a", name="Desk left"), P.Device(key="b", name="Desk right")]
    with pytest.raises(P.LightsError) as excinfo:
        P.resolve("desk", devices)
    assert "2 lights" in str(excinfo.value)


def test_an_unknown_target_says_how_to_list():
    with pytest.raises(P.LightsError) as excinfo:
        P.resolve("attic", [])
    assert "discover" in excinfo.value.hint


def test_the_cloud_payload_shape(monkeypatch):
    seen = {}

    def fake_request(path, key, body=None):
        seen.update(path=path, key=key, body=body)
        return {"data": {}}

    monkeypatch.setattr(P, "_cloud_request", fake_request)
    P.cloud_brightness("KEY", "device-1", "H6040", 40)
    assert seen["path"] == "/devices/control"
    assert seen["body"]["cmd"] == {"name": "brightness", "value": 40}


def test_cloud_scene_payload(monkeypatch):
    seen = {}
    monkeypatch.setattr(P, "_cloud_request", lambda path, key, body=None: seen.update(body=body) or {})
    P.cloud_scene("KEY", "d", "m", 42)
    assert seen["body"]["cmd"] == {"name": "scene", "value": {"sceneId": 42}}


def test_home_assistant_lists_only_lights(monkeypatch):
    states = [{"entity_id": "light.desk", "state": "on", "attributes": {"friendly_name": "Desk"}},
              {"entity_id": "switch.fan", "state": "on", "attributes": {}}]
    monkeypatch.setattr(P, "_ha_request", lambda *a, **k: states)
    devices = P.ha_lights("http://ha.local:8123", "token")
    assert [d.key for d in devices] == ["ha:light.desk"]
    assert devices[0].name == "Desk"


def test_home_assistant_turn_on_carries_brightness(monkeypatch):
    seen = {}
    monkeypatch.setattr(P, "_ha_request", lambda url, token, path, body=None: seen.update(path=path, body=body))
    P.ha_service("http://ha.local:8123", "token", "light.desk", brightness_pct=30)
    assert seen["path"] == "/api/services/light/turn_on"
    assert seen["body"] == {"entity_id": "light.desk", "brightness_pct": 30}


def test_control_dispatches_to_the_lan_provider(monkeypatch):
    monkeypatch.setattr(P, "scan", lambda timeout=3.0: [P.Device(key="lan:1.2.3.4", name="Desk", ip="1.2.3.4")])
    sent = {}
    monkeypatch.setattr(P, "lan_brightness", lambda ip, pct: sent.update(ip=ip, pct=pct))
    result = runner.invoke(app, ["brightness", "45", "desk", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["provider"] == "lan"
    assert sent == {"ip": "1.2.3.4", "pct": 45}


def test_status_reports_which_providers_are_ready(monkeypatch):
    monkeypatch.setenv("GOVEE_API_KEY", "AIza-fake-key-123456")
    data = P.status()
    assert data["providers"]["lan"] is True
    assert data["providers"]["cloud"] is True
    assert data["govee_key"].startswith("AIza")


def test_a_401_from_the_cloud_masks_the_key(monkeypatch):
    class Boom:
        code = 401

        def read(self):
            return b"unauthorized"

    def fake_urlopen(request, timeout=10):
        raise P.urllib.error.HTTPError("https://example", 401, "Unauthorized", {}, None)

    monkeypatch.setattr(P.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(P.LightsError) as excinfo:
        P._cloud_request("/devices", "SECRETKEY123456789")
    assert "SECRETKEY" not in str(excinfo.value)
    assert "API key" in str(excinfo.value)


def test_discover_with_no_devices_says_what_to_check(monkeypatch):
    monkeypatch.setattr(P, "scan", lambda timeout=3.0: [])
    result = runner.invoke(app, ["discover"])
    assert result.exit_code == 1
    assert "LAN Control" in result.output


def test_discover_prints_a_table(monkeypatch):
    monkeypatch.setattr(P, "scan", lambda timeout=3.0: [
        P.Device(key="lan:192.0.2.10", name="Desk", ip="192.0.2.10", sku="H6040")])
    result = runner.invoke(app, ["discover"])
    assert result.exit_code == 0, result.output
    assert "Desk" in result.output
    assert "H6040" in result.output
