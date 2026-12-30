"""Optional providers — a missing extra gives the install line, never a traceback."""

from __future__ import annotations

import sys
import types

import pytest

from navig_home.errors import NotConfigured
from navig_home.inventory import Device
import navig_home.providers as providers
from navig_home.providers import base, broadlink, manual, miio, tuya
from navig_home.providers.base import ProviderError


def _tuya_device(**overrides) -> Device:
    data = {
        "id": "bedroom-plug",
        "name": "Bedroom plug",
        "kind": "switch",
        "provider": "tuya",
        "dev_id": "tuya-device-id",
        "address": "192.0.2.30",
        "token_env": "NAVIG_TUYA_KEY",
        "dps": {"power": "1", "brightness": "2"},
        "scale": {"brightness": 10},
        "capabilities": ["power", "toggle", "brightness", "dp"],
    }
    data.update(overrides)
    return Device(**data)


def _miio_device(**overrides) -> Device:
    data = {
        "id": "aspirateur",
        "name": "Aspirateur",
        "kind": "vacuum",
        "provider": "miio",
        "address": "192.0.2.50",
        "token_env": "NAVIG_VACUUM_TOKEN",
        "capabilities": ["power", "vacuum", "fan"],
    }
    data.update(overrides)
    return Device(**data)


def _broadlink_device(**overrides) -> Device:
    data = {
        "id": "living-room-ac",
        "name": "Living-room AC",
        "kind": "climate",
        "provider": "broadlink",
        "address": "192.0.2.70",
        "mac": "aa:bb:cc:dd:ee:ff",
        "devtype": "0x2712",
        "ir": {"on": "2600aabb", "off": "2600ccdd", "cool_22": "2600eeff"},
        "capabilities": ["power", "target_temp", "mode"],
    }
    data.update(overrides)
    return Device(**data)


# ── dependency gaps ──────────────────────────────────────────────────────


@pytest.mark.parametrize(("module", "extra"), [
    ("tinytuya", "tuya"),
    ("miio", "miio"),
    ("broadlink", "broadlink"),
])
def test_a_missing_optional_dependency_names_its_install_line(monkeypatch, module, extra):
    monkeypatch.setitem(sys.modules, module, None)
    target = {"tinytuya": tuya, "miio": miio, "broadlink": broadlink}[module]
    with pytest.raises(NotConfigured) as excinfo:
        if module == "tinytuya":
            target.state(_tuya_device())
        elif module == "miio":
            target.state(_miio_device())
        else:
            target.power(_broadlink_device(), True)
    assert f"navig-home[{extra}]" in excinfo.value.hint


def test_readiness_reports_missing_extras_as_not_ready(monkeypatch):
    monkeypatch.setattr(base, "installed", lambda module: False)
    states = {state.provider: state for state in providers.readiness()}
    assert states["ha"].ready is False
    assert states["govee"].ready is True
    assert states["manual"].ready is True
    assert states["tuya"].ready is False
    assert "navig-home[tuya]" in states["tuya"].hint


# ── Tuya ─────────────────────────────────────────────────────────────────


class FakeTinytuyaDevice:
    instances: list["FakeTinytuyaDevice"] = []
    dps: dict[str, object] = {"1": True, "2": 400}

    def __init__(self, dev_id, address, local_key, version=3.3):
        self.dev_id = dev_id
        self.address = address
        self.local_key = local_key
        self.version = version
        self.writes: list[tuple[str, object]] = []
        FakeTinytuyaDevice.instances.append(self)

    def status(self):
        return {"dps": dict(FakeTinytuyaDevice.dps)}

    def set_value(self, datapoint, value):
        self.writes.append((str(datapoint), value))


@pytest.fixture
def fake_tinytuya(monkeypatch):
    FakeTinytuyaDevice.instances = []
    FakeTinytuyaDevice.dps = {"1": True, "2": 400}
    monkeypatch.setitem(sys.modules, "tinytuya",
                        types.SimpleNamespace(Device=FakeTinytuyaDevice))
    monkeypatch.setattr(base, "installed", lambda module: module == "tinytuya")
    monkeypatch.setenv("NAVIG_TUYA_KEY", "0123456789abcdef")
    return FakeTinytuyaDevice


def test_tuya_opens_the_device_with_its_declared_version(fake_tinytuya):
    tuya.state(_tuya_device(version="3.4"))
    instance = fake_tinytuya.instances[0]
    assert instance.dev_id == "tuya-device-id"
    assert instance.address == "192.0.2.30"
    assert instance.version == 3.4


def test_tuya_state_decodes_and_scales_datapoints(fake_tinytuya):
    state = tuya.state(_tuya_device())
    assert state["power"] == "on"
    assert state["attributes"]["brightness_pct"] == 40
    assert state["online"] is True


def test_tuya_power_writes_the_mapped_datapoint(fake_tinytuya):
    result = tuya.power(_tuya_device(), False)
    assert fake_tinytuya.instances[0].writes == [("1", False)]
    assert result["power"] is False


def test_tuya_toggle_reads_then_writes_the_opposite(fake_tinytuya):
    tuya.toggle(_tuya_device())
    writes = [write for instance in fake_tinytuya.instances for write in instance.writes]
    assert writes == [("1", False)]


def test_tuya_apply_scales_integer_datapoints(fake_tinytuya):
    tuya.apply(_tuya_device(), {"brightness": 50})
    assert fake_tinytuya.instances[0].writes == [("2", 500)]


def test_tuya_raw_datapoints_pass_through(fake_tinytuya):
    tuya.apply(_tuya_device(), {"dp": {"3": "auto"}})
    assert fake_tinytuya.instances[0].writes == [("3", "auto")]


def test_tuya_unmapped_capability_says_how_to_map_it(fake_tinytuya):
    with pytest.raises(NotConfigured) as excinfo:
        tuya.apply(_tuya_device(), {"humidity": 55})
    assert "--dp" in excinfo.value.hint


def test_tuya_missing_local_key_names_the_variable(monkeypatch):
    monkeypatch.setitem(sys.modules, "tinytuya",
                        types.SimpleNamespace(Device=FakeTinytuyaDevice))
    with pytest.raises(NotConfigured) as excinfo:
        tuya.state(_tuya_device())
    assert "NAVIG_TUYA_KEY" in str(excinfo.value)


def test_tuya_colour_is_the_twelve_char_hsv_hex():
    value = tuya.tuya_colour(255, 0, 0)
    assert len(value) == 12
    assert value.startswith("0000")  # hue 0, full saturation and value


def test_a_tuya_vacuum_without_actions_says_where_they_come_from():
    with pytest.raises(ProviderError) as excinfo:
        tuya.vacuum_action(_tuya_device(kind="vacuum"), "dock")
    assert "navig home connect tuya" in excinfo.value.hint


# ── miIO ─────────────────────────────────────────────────────────────────


class FakeVacuum:
    instances: list["FakeVacuum"] = []
    calls: list[tuple[str, object]] = []

    def __init__(self, ip, token):
        self.ip = ip
        self.token = token
        FakeVacuum.instances.append(self)

    def status(self):
        return {"power": "on", "state": "cleaning", "battery": 87, "fan_speed": "turbo"}

    def start(self):
        FakeVacuum.calls.append(("start", None))

    def stop(self):
        FakeVacuum.calls.append(("stop", None))

    def pause(self):
        FakeVacuum.calls.append(("pause", None))

    def home(self):
        FakeVacuum.calls.append(("home", None))

    def locate(self):
        FakeVacuum.calls.append(("locate", None))

    def clean_spot(self):
        FakeVacuum.calls.append(("clean_spot", None))

    def set_fan_speed(self, value):
        FakeVacuum.calls.append(("set_fan_speed", value))


class FakeMiioDevice:
    instances: list["FakeMiioDevice"] = []
    calls: list[tuple[str, list[object]]] = []

    def __init__(self, ip, token):
        self.ip = ip
        FakeMiioDevice.instances.append(self)

    def status(self):
        return {"power": True, "humidity": 48, "target_humidity": 55}

    def send(self, method, params):
        FakeMiioDevice.calls.append((method, params))
        return ["ok"]


@pytest.fixture
def fake_miio(monkeypatch):
    FakeVacuum.instances = []
    FakeVacuum.calls = []
    FakeMiioDevice.instances = []
    FakeMiioDevice.calls = []
    monkeypatch.setitem(sys.modules, "miio",
                        types.SimpleNamespace(Vacuum=FakeVacuum, Device=FakeMiioDevice))
    monkeypatch.setenv("NAVIG_VACUUM_TOKEN", "0" * 32)
    return FakeVacuum, FakeMiioDevice


def test_miio_state_normalizes_the_status_object(fake_miio):
    state = miio.state(_miio_device())
    assert state["power"] == "on"
    assert state["attributes"]["status"] == "cleaning"
    assert state["attributes"]["battery"] == 87
    assert state["attributes"]["fan"] == "turbo"


def test_miio_vacuum_actions_call_their_methods(fake_miio):
    miio.vacuum_action(_miio_device(), "dock")
    miio.vacuum_action(_miio_device(), "spot")
    miio.vacuum_action(_miio_device(), "locate")
    assert fake_miio[0].calls == [("home", None), ("clean_spot", None), ("locate", None)]


def test_miio_power_starts_and_stops_a_vacuum(fake_miio):
    miio.power(_miio_device(), True)
    miio.power(_miio_device(), False)
    assert fake_miio[0].calls == [("start", None), ("stop", None)]


def test_miio_fan_speed_goes_through_the_convenience_method(fake_miio):
    miio.apply(_miio_device(), {"fan": "turbo"})
    assert fake_miio[0].calls == [("set_fan_speed", "turbo")]


def test_miio_generic_device_uses_rpc_sends(fake_miio):
    device = _miio_device(id="humidifier", kind="humidifier", capabilities=["power", "humidity"])
    miio.apply(device, {"humidity": 55})
    assert fake_miio[1].calls == [("set_humidity", [55])]
    miio.power(device, True)
    assert fake_miio[1].calls[-1] == ("set_power", ["on"])


def test_miio_unknown_vacuum_method_names_the_fallback(monkeypatch):
    class BareVacuum:
        def __init__(self, ip, token):
            pass

        def status(self):
            return {}

    monkeypatch.setitem(sys.modules, "miio", types.SimpleNamespace(Vacuum=BareVacuum))
    monkeypatch.setenv("NAVIG_VACUUM_TOKEN", "0" * 32)
    with pytest.raises(ProviderError) as excinfo:
        miio.vacuum_action(_miio_device(), "spot")
    assert "Home Assistant" in excinfo.value.hint


# ── Broadlink ────────────────────────────────────────────────────────────


class FakeBroadlinkDevice:
    instances: list["FakeBroadlinkDevice"] = []
    packets: list[bytes] = []

    def __init__(self, host, mac, devtype):
        self.host = host
        self.mac = mac
        self.devtype = devtype
        FakeBroadlinkDevice.instances.append(self)

    def auth(self):
        return None

    def send_data(self, packet):
        FakeBroadlinkDevice.packets.append(packet)


@pytest.fixture
def fake_broadlink(monkeypatch):
    FakeBroadlinkDevice.instances = []
    FakeBroadlinkDevice.packets = []
    monkeypatch.setitem(sys.modules, "broadlink",
                        types.SimpleNamespace(Device=FakeBroadlinkDevice))
    monkeypatch.setattr(base, "installed", lambda module: module == "broadlink")
    return FakeBroadlinkDevice


def test_broadlink_power_sends_the_learned_packet(fake_broadlink):
    result = broadlink.power(_broadlink_device(), True)
    assert fake_broadlink.packets == [bytes.fromhex("2600aabb")]
    assert result["code"] == "on"
    instance = fake_broadlink.instances[0]
    assert instance.host == ("192.0.2.70", 80)
    assert instance.mac == bytes.fromhex("aabbccddeeff")
    assert instance.devtype == 0x2712


def test_broadlink_climate_picks_the_mode_temperature_code(fake_broadlink):
    broadlink.apply(_broadlink_device(), {"mode": "cool", "target_temp": 22})
    assert fake_broadlink.packets == [bytes.fromhex("2600eeff")]


def test_broadlink_missing_code_lists_what_is_stored(fake_broadlink):
    with pytest.raises(NotConfigured) as excinfo:
        broadlink.power(_broadlink_device(ir={"off": "2600ccdd"}), True)
    assert "stored keys: off" in excinfo.value.hint


def test_broadlink_state_is_send_only():
    with pytest.raises(ProviderError) as excinfo:
        broadlink.state(_broadlink_device())
    assert "send-only" in str(excinfo.value)


def test_manual_devices_never_fake_control():
    device = Device(id="mystery", name="Mystery", kind="other", provider="manual")
    assert manual.state(device)["power"] == "unknown"
    with pytest.raises(ProviderError) as excinfo:
        manual.power(device, True)
    assert "inventory-only" in str(excinfo.value)
