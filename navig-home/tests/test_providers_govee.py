"""Govee — the LAN UDP protocol (commands and state) and the developer cloud."""

from __future__ import annotations

import json

import pytest

from navig_home.inventory import Device
from navig_home.providers import govee
from navig_home.providers.base import ProviderError


def _lan_device(**overrides) -> Device:
    data = {
        "id": "desk-lamp",
        "name": "Desk lamp",
        "kind": "light",
        "provider": "govee",
        "address": "192.0.2.10",
        "model": "H6159",
        "capabilities": ["power", "toggle", "brightness", "color", "color_temp"],
    }
    data.update(overrides)
    return Device(**data)


def _cloud_device(**overrides) -> Device:
    data = {
        "id": "cloud-lamp",
        "name": "Cloud lamp",
        "kind": "light",
        "provider": "govee",
        "dev_id": "AB:CD:EF",
        "model": "H6159",
        "capabilities": ["power", "brightness", "color", "color_temp"],
    }
    data.update(overrides)
    return Device(**data)


def test_the_scan_packet_is_the_govee_scan():
    payload = json.loads(govee.scan_packet())
    assert payload["msg"]["cmd"] == "scan"
    assert payload["msg"]["data"]["account_topic"] == "reserve"


def test_lan_turn_sends_the_documented_packet(monkeypatch):
    sent = {}
    monkeypatch.setattr(govee, "_udp_send",
                        lambda ip, message, timeout=2.0: sent.update(ip=ip, message=message))
    govee.lan_turn("192.0.2.10", True)
    assert sent == {"ip": "192.0.2.10",
                    "message": {"msg": {"cmd": "turn", "data": {"value": 1}}}}


def test_lan_brightness_is_clamped(monkeypatch):
    sent = {}
    monkeypatch.setattr(govee, "_udp_send",
                        lambda ip, message, timeout=2.0: sent.update(message=message))
    govee.lan_brightness("192.0.2.10", 140)
    assert sent["message"]["msg"]["data"]["value"] == 100


def test_lan_colour_and_temperature_packets(monkeypatch):
    sent = {}
    monkeypatch.setattr(govee, "_udp_send",
                        lambda ip, message, timeout=2.0: sent.update(message=message))
    govee.lan_color("192.0.2.10", 255, 136, 0)
    data = sent["message"]["msg"]["data"]
    assert data["color"] == {"r": 255, "g": 136, "b": 0}
    assert data["colorTemInKelvin"] == 0
    govee.lan_color_temp("192.0.2.10", 12000)
    assert sent["message"]["msg"]["data"]["colorTemInKelvin"] == 9000


def test_apply_routes_lan_commands(monkeypatch):
    calls = []
    monkeypatch.setattr(govee, "lan_turn", lambda ip, on: calls.append(("turn", ip, on)))
    monkeypatch.setattr(govee, "lan_brightness",
                        lambda ip, pct: calls.append(("brightness", ip, pct)))
    monkeypatch.setattr(govee, "lan_color",
                        lambda ip, r, g, b: calls.append(("color", ip, r, g, b)))
    result = govee.apply(_lan_device(), {"power": True, "brightness": 40,
                                         "color": "#ff8800"})
    assert result["via"] == "lan"
    assert calls == [("turn", "192.0.2.10", True),
                     ("brightness", "192.0.2.10", 40),
                     ("color", "192.0.2.10", 255, 136, 0)]


def test_the_cloud_control_payload_carries_device_model_and_command(monkeypatch):
    seen = {}

    def fake_request(path, key, body=None):
        seen.update(path=path, key=key, body=body)
        return {"data": {}}

    monkeypatch.setattr(govee, "_cloud_request", fake_request)
    govee.cloud_control("KEY", "AB:CD", "H6159",
                        {"name": "brightness", "value": 40})
    assert seen == {
        "path": "/devices/control",
        "key": "KEY",
        "body": {"device": "AB:CD", "model": "H6159",
                 "cmd": {"name": "brightness", "value": 40}},
    }


def test_cloud_state_is_normalized():
    payload = {"data": {"device": "AB:CD", "model": "H6159", "properties": [
        {"online": True}, {"powerState": "on"}, {"brightness": 40}, {"colorTem": 2700},
    ]}}
    state = govee.normalize_cloud_state(payload)
    assert state["power"] == "on"
    assert state["online"] is True
    assert state["attributes"] == {"brightness_pct": 40, "color_temp_kelvin": 2700}


class _Wire:
    """A UDP socket that gives back what it was handed, then times out."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def setsockopt(self, *_):
        pass

    def bind(self, address):
        assert address == ("", 4002)

    def settimeout(self, seconds):
        assert seconds > 0

    def recvfrom(self, _size):
        if not self.answers:
            raise TimeoutError
        return self.answers.pop(0)


def _status(**data) -> bytes:
    return json.dumps({"msg": {"cmd": "devStatus", "data": {
        "onOff": 1, "brightness": 40, "color": {"r": 255, "g": 136, "b": 0},
        "colorTemInKelvin": 0, **data}}}).encode()


def _wire(monkeypatch, *answers) -> list:
    asked = []
    monkeypatch.setattr(govee.socket, "socket", lambda *a: _Wire(*answers))
    monkeypatch.setattr(govee, "_udp_send", lambda ip, message, timeout=2.0: asked.append(
        (ip, message["msg"]["cmd"])))
    return asked


def test_a_light_says_how_it_is(monkeypatch):
    asked = _wire(monkeypatch, (_status(), ("192.0.2.10", 4003)))
    assert govee.state(_lan_device()) == {
        "power": "on", "state": "on", "online": True,
        "attributes": {"brightness_pct": 40, "color": "#ff8800"}}
    assert asked == [("192.0.2.10", "devStatus")]


def test_white_light_is_a_temperature_not_a_colour():
    state = govee.parse_lan_status(_status(onOff=0, colorTemInKelvin=2700))
    assert state["power"] == "off"
    assert state["attributes"] == {"brightness_pct": 40, "color_temp_kelvin": 2700}


def test_another_light_or_another_packet_is_not_the_answer(monkeypatch):
    _wire(monkeypatch, (_status(), ("192.0.2.99", 4003)),
          (govee.scan_packet(), ("192.0.2.10", 4003)), (b"\xff", ("192.0.2.10", 4003)),
          (_status(brightness=7), ("192.0.2.10", 4003)))
    assert govee.lan_status("192.0.2.10")["attributes"]["brightness_pct"] == 7


def test_a_silent_light_is_asked_twice_and_then_reported(monkeypatch):
    asked = _wire(monkeypatch)
    with pytest.raises(ProviderError) as excinfo:
        govee.state(_lan_device())
    assert len(asked) == 2
    assert "LAN Control" in excinfo.value.hint


def test_power_prefers_lan_when_an_address_exists(monkeypatch):
    sent = {}
    monkeypatch.setattr(govee, "lan_turn",
                        lambda ip, on: sent.update(via="lan", ip=ip, on=on))

    def explode(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("cloud was used for a LAN device")

    monkeypatch.setattr(govee, "_cloud_request", explode)
    result = govee.power(_lan_device(), True)
    assert result["via"] == "lan"
    assert sent == {"via": "lan", "ip": "192.0.2.10", "on": True}


def test_power_uses_the_cloud_for_a_cloud_only_device(monkeypatch):
    monkeypatch.setenv("GOVEE_API_KEY", "AIza-fake-key-123456")
    sent = {}
    monkeypatch.setattr(govee, "cloud_control",
                        lambda key, dev, model, cmd: sent.update(dev=dev, model=model, cmd=cmd))
    govee.power(_cloud_device(), False)
    assert sent["cmd"] == {"name": "turn", "value": "off"}


def test_a_missing_cloud_key_is_a_config_error(monkeypatch):
    from navig_home.errors import NotConfigured

    with pytest.raises(NotConfigured) as excinfo:
        govee.power(_cloud_device(), True)
    assert "GOVEE_API_KEY" in excinfo.value.hint


@pytest.mark.parametrize(("now", "then"), [("on", False), ("off", True)])
def test_toggle_reads_the_light_first(monkeypatch, now, then):
    sent = []
    monkeypatch.setattr(govee, "lan_status", lambda ip: {"power": now})
    monkeypatch.setattr(govee, "lan_turn", lambda ip, on: sent.append((ip, on)))
    govee.toggle(_lan_device())
    assert sent == [("192.0.2.10", then)]


def test_ready_masks_the_cloud_key(monkeypatch):
    state = govee.ready()
    assert state.ready is True
    assert "LAN" in state.detail
    monkeypatch.setenv("GOVEE_API_KEY", "AIza-fake-key-123456")
    assert "AIza…3456" in govee.ready().detail


def test_unsupported_attributes_are_refused():
    with pytest.raises(ProviderError) as excinfo:
        govee.apply(_lan_device(), {"target_temp": 22})
    assert "cannot set" in str(excinfo.value)


def test_a_bad_colour_is_actionable(monkeypatch):
    monkeypatch.setattr(govee, "_udp_send", lambda *a, **k: None)
    with pytest.raises(ProviderError) as excinfo:
        govee.apply(_lan_device(), {"color": "not-a-colour"})
    assert "#rrggbb" in excinfo.value.hint
