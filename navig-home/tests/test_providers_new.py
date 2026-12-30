"""Dreo, VeSync and Lefant: cloud/local control with fakes, and no fake success."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from navig_home import inventory
from navig_home.errors import NotConfigured
from navig_home.inventory import Device
from navig_home.providers import base, dreo, lefant, tuya, vesync
from navig_home.providers.base import ProviderError


# ── Dreo ─────────────────────────────────────────────────────────────────


class FakeDreoDevice:
    def __init__(self) -> None:
        self.serial_number = "SN-DREO-1"
        self.name = "Bedroom Humidifier"
        self.is_on = False
        self.mode = "auto"
        self.modes = ["auto", "sleep", "normal"]
        self.humidity = 48
        self.target_humidity = 45
        self.target_humidity_range = (30, 90)
        self.mist_level = 1
        self.water_level_percent = 80
        self.worktime = 120
        self.filtertime = 0
        self.display_light = True
        self.ambient_light = False


class FakePyDreo:
    instances: list["FakePyDreo"] = []
    calls: list[tuple[str, object]] = []
    login_ok = True
    load_ok = True

    def __init__(self, username, password, region=None):
        self.username = username
        self.password = password
        self.region = region
        self.devices: list[FakeDreoDevice] = []
        FakePyDreo.instances.append(self)

    def login(self):
        return FakePyDreo.login_ok

    def load_devices(self):
        if FakePyDreo.load_ok:
            self.devices = [FakeDreoDevice()]
        return FakePyDreo.load_ok

    def start_transport(self):
        FakePyDreo.calls.append(("start", None))

    def stop_transport(self):
        FakePyDreo.calls.append(("stop", None))


@pytest.fixture
def fake_dreo(monkeypatch):
    FakePyDreo.instances = []
    FakePyDreo.calls = []
    FakePyDreo.login_ok = True
    FakePyDreo.load_ok = True
    monkeypatch.setitem(sys.modules, "pydreo", SimpleNamespace(PyDreo=FakePyDreo))
    monkeypatch.setattr(base, "installed", lambda module: module == "pydreo")
    monkeypatch.setenv("NAVIG_DREO_USERNAME", "owner@example.com")
    monkeypatch.setenv("NAVIG_DREO_PASSWORD", "dreo-secret")
    return FakePyDreo


def _dreo_device(**overrides) -> Device:
    data = {
        "id": "bedroom-humidifier",
        "name": "Bedroom Humidifier",
        "kind": "humidifier",
        "provider": "dreo",
        "dev_id": "SN-DREO-1",
        "capabilities": ["power", "toggle", "humidity", "mode", "fan"],
    }
    data.update(overrides)
    return Device(**data)


def test_dreo_needs_its_optional_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "pydreo", None)
    monkeypatch.setattr(base, "installed", lambda module: False)
    state = dreo.ready()
    assert state.ready is False
    assert "navig-home[dreo]" in state.hint
    with pytest.raises(NotConfigured) as excinfo:
        dreo.state(_dreo_device())
    assert "navig-home[dreo]" in excinfo.value.hint


def test_dreo_needs_the_account_credentials(fake_dreo, monkeypatch):
    monkeypatch.delenv("NAVIG_DREO_USERNAME")
    monkeypatch.delenv("NAVIG_DREO_PASSWORD")
    with pytest.raises(NotConfigured) as excinfo:
        dreo.state(_dreo_device())
    assert "NAVIG_DREO_USERNAME" in excinfo.value.hint


def test_dreo_login_and_region_are_used(fake_dreo, monkeypatch):
    monkeypatch.setenv("NAVIG_DREO_REGION", "eu")
    dreo.state(_dreo_device())
    manager = fake_dreo.instances[0]
    assert manager.username == "owner@example.com"
    assert manager.password == "dreo-secret"
    assert manager.region == "EU"


def test_dreo_refuses_a_refused_login(fake_dreo):
    fake_dreo.login_ok = False
    with pytest.raises(ProviderError) as excinfo:
        dreo.state(_dreo_device())
    assert "refused" in str(excinfo.value)


def test_dreo_state_normalises_the_device(fake_dreo):
    state = dreo.state(_dreo_device())
    assert state["power"] == "off"
    attributes = state["attributes"]
    assert attributes["mode"] == "auto"
    assert attributes["humidity"] == 48
    assert attributes["humidity_target"] == 45
    assert attributes["fan"] == 1
    assert attributes["water_level"] == 80
    assert attributes["display"] is True


def test_dreo_power_runs_a_transport_around_the_command(fake_dreo):
    payload = dreo.power(_dreo_device(), True)
    assert payload["power"] == "on"
    device = fake_dreo.instances[0].devices[0]
    assert device.is_on is True
    assert fake_dreo.calls == [("start", None), ("stop", None)]


def test_dreo_toggle_reads_then_writes(fake_dreo):
    dreo.toggle(_dreo_device())
    assert fake_dreo.instances[-1].devices[0].is_on is True


def test_dreo_apply_sets_humidity_mode_and_fan(fake_dreo):
    dreo.apply(_dreo_device(), {"humidity": 55, "mode": "sleep", "fan": "high"})
    device = fake_dreo.instances[0].devices[0]
    assert device.target_humidity == 55
    assert device.mode == "sleep"
    assert device.mist_level == 3


def test_dreo_validates_mode_and_humidity_ranges(fake_dreo):
    with pytest.raises(ProviderError) as excinfo:
        dreo.apply(_dreo_device(), {"mode": "turbo"})
    assert "available modes" in excinfo.value.hint
    with pytest.raises(ProviderError):
        dreo.apply(_dreo_device(), {"humidity": 99})
    with pytest.raises(ProviderError):
        dreo.apply(_dreo_device(), {"fan": "maximum"})


def test_dreo_refuses_unknown_attributes(fake_dreo):
    with pytest.raises(ProviderError) as excinfo:
        dreo.apply(_dreo_device(), {"brightness": 30})
    assert "cannot set" in str(excinfo.value)


def test_dreo_not_found_lists_the_account_devices(fake_dreo):
    with pytest.raises(NotConfigured) as excinfo:
        dreo.state(_dreo_device(dev_id="other", name="Nope"))
    assert "SN-DREO-1" in excinfo.value.hint


def test_dreo_check_counts_devices(fake_dreo):
    payload = dreo.check()
    assert payload["provider"] == "dreo"
    assert payload["devices"] == 1


def test_dreo_vacuum_is_refused(fake_dreo):
    with pytest.raises(ProviderError):
        dreo.vacuum_action(_dreo_device(), "start")


# ── VeSync ───────────────────────────────────────────────────────────────


class FakePurifierState:
    device_status = "on"
    mode = "auto"
    fan_level = 2
    pm25 = 12
    air_quality_level = "excellent"
    filter_life = 87
    display_status = "on"
    child_lock = False
    connection_status = "online"


class FakePurifier:
    cid = "CID-VESYNC-1"
    device_name = "Levoit Core 300"
    fan_levels = [1, 2, 3]
    state = FakePurifierState()

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    async def toggle_switch(self, on):
        self.calls.append(("toggle_switch", on))
        return True

    async def set_mode(self, mode):
        self.calls.append(("set_mode", mode))
        return True

    async def set_fan_speed(self, level):
        self.calls.append(("set_fan_speed", level))
        return True


class FakeVeSyncAsync:
    instances: list["FakeVeSyncAsync"] = []

    def __init__(self, username, password, country_code="US", time_zone="UTC"):
        self.username = username
        self.country_code = country_code
        self.devices = [FakePurifier()]
        FakeVeSyncAsync.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def login(self):
        return True

    async def update(self):
        return True


@pytest.fixture
def fake_vesync(monkeypatch):
    FakeVeSyncAsync.instances = []
    monkeypatch.setitem(sys.modules, "pyvesync", SimpleNamespace(VeSync=FakeVeSyncAsync))
    monkeypatch.setattr(base, "installed", lambda module: module == "pyvesync")
    monkeypatch.setenv("NAVIG_VESYNC_USERNAME", "owner@example.com")
    monkeypatch.setenv("NAVIG_VESYNC_PASSWORD", "vesync-secret")
    return FakeVeSyncAsync


def _purifier(**overrides) -> Device:
    data = {
        "id": "levoit-core",
        "name": "Levoit Core 300",
        "kind": "purifier",
        "provider": "vesync",
        "dev_id": "CID-VESYNC-1",
        "capabilities": ["power", "toggle", "mode", "fan"],
    }
    data.update(overrides)
    return Device(**data)


def test_vesync_needs_its_optional_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "pyvesync", None)
    monkeypatch.setattr(base, "installed", lambda module: False)
    state = vesync.ready()
    assert state.ready is False
    assert "navig-home[vesync]" in state.hint


def test_vesync_needs_credentials(fake_vesync, monkeypatch):
    monkeypatch.delenv("NAVIG_VESYNC_USERNAME")
    monkeypatch.delenv("NAVIG_VESYNC_PASSWORD")
    with pytest.raises(NotConfigured) as excinfo:
        vesync.state(_purifier())
    assert "navig home connect vesync" in excinfo.value.hint


def test_vesync_async_state_is_normalised(fake_vesync):
    state = vesync.state(_purifier())
    assert state["power"] == "on"
    attributes = state["attributes"]
    assert attributes["mode"] == "auto"
    assert attributes["fan"] == 2
    assert attributes["pm25"] == 12
    assert attributes["air_quality"] == "excellent"
    assert attributes["filter_life"] == 87
    assert attributes["display"] is True


def test_vesync_async_power_and_mode_and_fan(fake_vesync):
    vesync.power(_purifier(), False)
    vesync.apply(_purifier(), {"mode": "sleep", "fan": 3})
    calls = [call for manager in fake_vesync.instances
             for device in manager.devices for call in device.calls]
    assert ("toggle_switch", False) in calls
    assert ("set_mode", "sleep") in calls
    assert ("set_fan_speed", 3) in calls


def test_vesync_toggle_reads_before_switching(fake_vesync):
    vesync.toggle(_purifier())
    device = fake_vesync.instances[-1].devices[0]
    assert device.calls == [("toggle_switch", False)]


def test_vesync_rejects_an_unsupported_fan_level(fake_vesync):
    with pytest.raises(ProviderError) as excinfo:
        vesync.apply(_purifier(), {"fan": 5})
    assert "1, 2, 3" in excinfo.value.hint


def test_vesync_refuses_unknown_attributes(fake_vesync):
    with pytest.raises(ProviderError):
        vesync.apply(_purifier(), {"humidity": 40})


def test_vesync_not_found_lists_cids(fake_vesync):
    with pytest.raises(NotConfigured) as excinfo:
        vesync.state(_purifier(dev_id="nope", name="Nope"))
    assert "CID-VESYNC-1" in excinfo.value.hint


def test_vesync_country_is_passed_when_configured(fake_vesync, monkeypatch):
    monkeypatch.setenv("NAVIG_VESYNC_COUNTRY", "fr")
    vesync.state(_purifier())
    assert fake_vesync.instances[0].country_code == "FR"


def test_vesync_check_counts_devices(fake_vesync):
    payload = vesync.check()
    assert payload["devices"] == 1


def test_vesync_supports_the_synchronous_2x_api(monkeypatch):
    class SyncPurifier:
        cid = "CID-SYNC-1"
        device_name = "Levoit Classic"
        is_on = True
        mode = "auto"
        fan_level = 1
        air_quality = "good"
        pm25 = 30
        filter_life = 50

        def turn_on(self):
            self.is_on = True

        def turn_off(self):
            self.is_on = False

        def auto_mode(self):
            self.mode = "auto"

        def manual_mode(self):
            self.mode = "manual"

        def sleep_mode(self):
            self.mode = "sleep"

        def change_fan_speed(self, level):
            self.fan_level = level

    class SyncManager:
        def __init__(self, username, password):
            self.devices = [SyncPurifier()]

        def login(self):
            return True

        def update(self):
            return True

    monkeypatch.setitem(sys.modules, "pyvesync",
                        SimpleNamespace(VeSync=SyncManager))
    monkeypatch.setenv("NAVIG_VESYNC_USERNAME", "owner@example.com")
    monkeypatch.setenv("NAVIG_VESYNC_PASSWORD", "vesync-secret")
    assert vesync.is_async(SimpleNamespace(VeSync=SyncManager)) is False
    state = vesync.state(_purifier(dev_id="CID-SYNC-1"))
    assert state["power"] == "on"
    payload = vesync.apply(_purifier(dev_id="CID-SYNC-1"), {"mode": "sleep", "fan": 2})
    assert payload["sent"] == {"mode": "sleep", "fan": 2}


# ── Lefant (a Tuya profile) ──────────────────────────────────────────────


def _lefant_device(**overrides) -> Device:
    data = {
        "id": "lefant",
        "name": "Lefant",
        "kind": "vacuum",
        "provider": "lefant",
        "dev_id": "tuya-id",
        "address": "198.51.100.40",
        "token_env": "NAVIG_LEFANT_KEY",
        "model": "M210 Pro Omni",
        "capabilities": ["power", "vacuum", "fan"],
    }
    data.update(overrides)
    return Device(**data)


def test_lefant_readiness_points_at_tuya(monkeypatch):
    monkeypatch.setattr(tuya, "ready", lambda: tuya.Readiness("tuya", False, "no tinytuya",
                                                              "install tinytuya"))
    state = lefant.ready()
    assert state.ready is False
    assert "navig-home[tuya]" in state.hint
    assert "M210" in state.detail or "Tuya" in state.detail


def test_lefant_ready_when_tuya_is():
    states = lefant.ready()
    assert states.ready in (True, False)
    if states.ready:
        assert "M210" in states.detail


def test_lefant_recognises_its_models():
    assert lefant.recognise(hostname="Lefant-M210") is True
    assert lefant.recognise(model="M210 Pro Omni") is True
    assert lefant.recognise(hostname="esp32s3") is False


def test_lefant_model_gating():
    assert lefant.model_supported("M210 Pro Omni") is True
    assert lefant.model_supported("") is True
    assert lefant.model_supported("T700") is False


def test_lefant_state_maps_the_datapoints(monkeypatch):
    monkeypatch.setattr(tuya, "read_dps", lambda device: {
        "1": "smart", "9": "strong", "23": 87})
    state = lefant.state(_lefant_device())
    assert state["power"] == "on"
    assert state["attributes"]["battery"] == 87
    assert state["attributes"]["suction"] == "strong"
    assert state["attributes"]["dp_profile_verified"] is True


def test_lefant_actions_write_the_validated_datapoints(monkeypatch):
    written: list[dict] = []

    def fake_apply(device, command):
        written.append(command["dp"])
        return {"sent": command["dp"]}

    monkeypatch.setattr(tuya, "apply", fake_apply)
    assert lefant.vacuum_action(_lefant_device(), "start")["action"] == "start"
    assert lefant.vacuum_action(_lefant_device(), "pause")["action"] == "pause"
    assert lefant.vacuum_action(_lefant_device(), "dock")["action"] == "dock"
    assert lefant.vacuum_action(_lefant_device(), "locate")["action"] == "locate"
    assert written == [{"1": "smart"}, {"2": True}, {"3": True}, {"27": True}]


def test_lefant_stop_is_pause_with_an_honest_note(monkeypatch):
    monkeypatch.setattr(tuya, "apply", lambda device, command: {"sent": command["dp"]})
    result = lefant.vacuum_action(_lefant_device(), "stop")
    assert result["action"] == "stop"
    assert "no hard stop" in result["note"]


def test_lefant_spot_is_not_in_the_profile(monkeypatch):
    monkeypatch.setattr(tuya, "apply", lambda device, command: {})
    with pytest.raises(ProviderError) as excinfo:
        lefant.vacuum_action(_lefant_device(), "spot")
    assert "raw DP" in excinfo.value.hint


def test_lefant_refuses_an_unvalidated_model(monkeypatch):
    monkeypatch.setattr(tuya, "apply", lambda device, command: {})
    with pytest.raises(NotConfigured) as excinfo:
        lefant.vacuum_action(_lefant_device(model="T700"), "start")
    assert "M210" in str(excinfo.value)
    assert "dp.1=smart" in excinfo.value.hint


def test_lefant_needs_the_tuya_fields():
    with pytest.raises(NotConfigured) as excinfo:
        lefant.state(_lefant_device(dev_id="", address="", token_env=""))
    assert "convert it" in excinfo.value.hint


def test_lefant_fan_maps_to_suction(monkeypatch):
    written: list[dict] = []
    monkeypatch.setattr(tuya, "apply",
                        lambda device, command: written.append(command["dp"]) or {})
    lefant.apply(_lefant_device(), {"fan": "low"})
    lefant.apply(_lefant_device(), {"fan": "strong"})
    assert written == [{"9": "gentle"}, {"9": "strong"}]


def test_lefant_raw_datapoints_pass_through(monkeypatch):
    written: list[dict] = []
    monkeypatch.setattr(tuya, "apply",
                        lambda device, command: written.append(command["dp"]) or {})
    lefant.apply(_lefant_device(model=""), {"dp": {"101": "x"}})
    assert written == [{"101": "x"}]


# ── inventory schema for the new providers ───────────────────────────────


def test_the_new_providers_are_valid_inventory_choices():
    for provider in ("dreo", "vesync", "somneo", "pjlink", "lefant"):
        assert provider in inventory.PROVIDERS


def test_a_somneo_device_needs_an_address():
    with pytest.raises(inventory.InventoryError) as excinfo:
        inventory.add(Device(id="wake", name="Wake", kind="light",
                             provider="somneo"))
    assert "address" in str(excinfo.value)


def test_a_pjlink_device_needs_an_address():
    with pytest.raises(inventory.InventoryError) as excinfo:
        inventory.add(Device(id="projector", name="Projector", kind="media",
                             provider="pjlink"))
    assert "address" in str(excinfo.value)


def test_a_lefant_device_needs_the_tuya_fields():
    with pytest.raises(inventory.InventoryError) as excinfo:
        inventory.add(Device(id="vac", name="Vac", kind="vacuum", provider="lefant"))
    assert "dev_id" in str(excinfo.value)


def test_an_alarm_slot_is_validated():
    with pytest.raises(inventory.InventoryError) as excinfo:
        inventory.add(Device(id="wake", name="Wake", kind="light", provider="somneo",
                             address="192.0.2.60", alarm="slot-nine"))
    assert "alarm0" in str(excinfo.value)


def test_the_purifier_kind_carries_its_capabilities():
    assert "fan" in inventory.KIND_CAPABILITIES["purifier"]
    assert "mode" in inventory.KIND_CAPABILITIES["purifier"]


def test_scan_hosts_route_a_lefant_to_tuya(monkeypatch):
    class Host:
        ip = "198.51.100.40"
        protocol = "tuya"
        kind = "vacuum"
        hostname = "Lefant-M210"
        vendor = ""

    devices = inventory.from_scan_hosts([Host()])
    assert devices[0].provider == "tuya"
    assert devices[0].kind == "vacuum"
    assert "Tuya" in devices[0].notes or "tuya" in devices[0].notes
