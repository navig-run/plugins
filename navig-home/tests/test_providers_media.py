"""The Alexa and TV providers, and speech on Echo speakers — no account, no TV."""

from __future__ import annotations

import sys
import types

import pytest

from navig_home import control, speech
from navig_home.errors import NotConfigured, UsageError
from navig_home.inventory import Device
from navig_home.providers import alexa, base, tuya, tv
from navig_home.providers.base import ProviderError

ECHO = Device(id="kitchen", name="Kitchen", room="kitchen", kind="media", provider="alexa",
              dev_id="SERIAL", capabilities=["volume", "media"])
ROBOT = Device(id="robot", name="Robot", kind="vacuum", provider="alexa", entity_id="e-1",
               actions={"start": "start Robot", "dock": "send Robot home"},
               capabilities=["power", "vacuum"])
TV = Device(id="tv", name="TV", kind="media", provider="tv", address="192.0.2.12",
            capabilities=["power", "volume", "media"])


# ── Alexa ────────────────────────────────────────────────────────────────


@pytest.fixture
def account(monkeypatch):
    """A signed-in account that records what it was asked."""
    calls = []

    class AmpError(Exception):
        hint = "check Alexa"

    class AmpLoginRequired(AmpError):
        pass

    def record(name, answer=None):
        async def method(login, *args):
            calls.append((name, *args))
            return answer
        return method

    player = types.SimpleNamespace(online=True, playing=True, volume=0.4, title="Song")
    home = types.SimpleNamespace(
        run=lambda action: __import__("asyncio").run(action("login")),
        player=record("player", player), tell=record("tell", "Kitchen"),
        switch=record("switch"), set_volume=record("set_volume"), media=record("media"))
    package = types.ModuleType("navig_alexa")
    amp = types.ModuleType("navig_alexa.amp")
    amp.AmpError, amp.AmpLoginRequired = AmpError, AmpLoginRequired
    package.amp, package.home = amp, home
    monkeypatch.setitem(sys.modules, "navig_alexa", package)
    monkeypatch.setitem(sys.modules, "navig_alexa.amp", amp)
    monkeypatch.setattr(base, "installed", lambda module: True)
    return types.SimpleNamespace(calls=calls, home=home, amp=amp)


def test_an_echo_reports_and_sets_its_volume(account):
    now = alexa.state(ECHO)
    assert (now["state"], now["attributes"]["volume"]) == ("playing", 0.4)
    alexa.apply(ECHO, {"volume": 0.3, "media": "pause"})
    assert account.calls[1:] == [("set_volume", 0.3, "SERIAL"), ("media", "pause", "SERIAL")]


def test_an_echo_has_no_power_switch(account):
    with pytest.raises(ProviderError):
        alexa.power(ECHO, True)
    with pytest.raises(ProviderError, match="brightness"):
        alexa.apply(ECHO, {"brightness": 10})
    assert account.calls == []


def test_a_vacuum_is_started_and_docked_in_words(account):
    alexa.power(ROBOT, True)
    result = alexa.vacuum_action(ROBOT, "dock")
    assert account.calls == [("tell", "start Robot"), ("tell", "send Robot home")]
    assert "does not report" in result["note"]
    with pytest.raises(ProviderError, match="locate"):
        alexa.vacuum_action(ROBOT, "locate")


def test_its_state_is_never_invented(account):
    assert alexa.state(ROBOT)["power"] == "unknown"
    with pytest.raises(ProviderError):
        alexa.toggle(ROBOT)


def test_a_lost_sign_in_says_how_to_sign_in(account):
    def lost(_action):
        raise account.amp.AmpLoginRequired("the session ended")

    account.home.run = lost
    with pytest.raises(NotConfigured) as error:
        alexa.state(ECHO)
    assert error.value.hint == alexa.CONNECT_HINT


# ── speech ───────────────────────────────────────────────────────────────


def test_echos_speak_and_the_room_is_respected():
    office = Device(id="office", name="Office", room="office", kind="media", provider="alexa",
                    dev_id="S2")
    said = []

    def sender(text, serials):
        said.append((text, serials))
        return dict.fromkeys(serials, "")

    result = speech.speak("Dinner", devices=[ECHO, office], room="office", alexa_sender=sender)
    assert said == [("Dinner", ["S2"])]
    assert [row["detail"] for row in result["delivered"]] == ["Office"]
    speech.speak("Dinner", devices=[ECHO, office], alexa_sender=sender)
    assert said[1][1] == ["SERIAL", "S2"]


def test_a_silent_echo_is_reported():
    with pytest.raises(NotConfigured, match="offline"):
        speech.speak("Hi", devices=[ECHO], alexa_sender=lambda text, serials: {
            "SERIAL": "the speaker is offline"})


def test_a_tv_is_not_a_speaker():
    with pytest.raises(UsageError):
        speech.speak("Hi", devices=[TV], device_id="tv")


# ── the TV ───────────────────────────────────────────────────────────────


@pytest.fixture
def screen(monkeypatch):
    pressed = []

    class TvError(Exception):
        hint = ""

    adb = types.SimpleNamespace(
        TvError=TvError, APPS={"netflix": "com.netflix.ninja"}, adb_path=lambda: "adb",
        answer={"serial": "192.0.2.12:5555", "state": "device"},
        state=lambda _adb, serial: {"awake": True, "model": "AFTKA",
                                    "current_app": "com.netflix.ninja/.Main"},
        press=lambda _adb, key, serial: pressed.append(key),
        launch=lambda _adb, name, serial: pressed.append(f"open {name}"),
        volume=lambda _adb, level=None, serial="": None)
    adb.connect = lambda _adb, address: adb.answer
    monkeypatch.setattr(tv, "_adb", lambda: adb)
    return types.SimpleNamespace(adb=adb, pressed=pressed)


def test_a_tv_reports_what_is_on(screen):
    now = tv.state(TV)
    assert (now["power"], now["attributes"]["app"]) == ("on", "netflix")
    assert "volume" not in now["attributes"]


def test_opening_an_app_wakes_the_tv(screen):
    control.settings(TV, {"app": "netflix"})
    assert screen.pressed == ["wake", "open netflix"]


def test_a_tv_without_a_volume_level_says_so(screen):
    with pytest.raises(ProviderError, match="volume level"):
        tv.apply(TV, {"volume": 0.5})


def test_a_tv_that_waits_for_the_owner_says_so(screen):
    screen.adb.answer = {"serial": "x", "state": "unauthorized"}
    with pytest.raises(ProviderError, match="accept") as error:
        tv.power(TV, True)
    assert "ADB Debugging" in error.value.hint


# ── Tuya's function map ──────────────────────────────────────────────────


def test_a_bulbs_map_becomes_the_inventorys_words():
    found = tuya.read_map("dj", {
        "20": {"code": "switch_led", "type": "Boolean", "values": {}},
        "21": {"code": "work_mode", "type": "Enum", "values": {"range": ["white", "colour"]}},
        "22": {"code": "bright_value_v2", "type": "Integer", "values": {"min": 10, "max": 1000}},
        "23": {"code": "temp_value_v2", "type": "Integer", "values": {"min": 0, "max": 1000}},
        "24": {"code": "colour_data_v2", "type": "Json", "values": {}},
    })
    assert found["kind"] == "light"
    assert found["dps"] == {"power": "20", "brightness": "22", "color": "24",
                            "color_temp": "23", "work_mode": "21"}
    assert found["scale"]["brightness"] == 10
    assert "toggle" in found["capabilities"]


def test_a_robot_with_modes_docks_by_its_mode():
    found = tuya.read_map("sd", {
        "1": {"code": "power", "type": "Boolean", "values": {}},
        "3": {"code": "mode", "type": "Enum", "values": {"range": ["smart", "chargego"]}},
    })
    assert found["actions"] == {"start": "1=true", "stop": "1=false", "dock": "3=chargego"}


def test_an_unknown_device_gets_nothing_it_did_not_publish():
    assert tuya.read_map("zz", {}) == {
        "kind": "other", "dps": {}, "scale": {}, "actions": {}, "capabilities": ["sensor"]}


def test_a_vacuum_action_sends_the_devices_own_value(monkeypatch):
    sent = []
    monkeypatch.setattr(tuya, "_write", lambda device, values: sent.append(values))
    robot = Device(id="r", name="R", kind="vacuum", provider="tuya", dev_id="d",
                   address="192.0.2.3", actions={"start": "1=true, 4=smart"})
    tuya.vacuum_action(robot, "start")
    assert sent == [{"1": True, "4": "smart"}]


@pytest.mark.parametrize("answer", [{"Error": "sign invalid"}, {"Payload": "wrong region"}])
def test_a_refused_project_is_an_error(answer):
    cloud = types.SimpleNamespace(error=None, getdevices=lambda include_map: answer)
    with pytest.raises(ProviderError, match="sign invalid|wrong region"):
        tuya.cloud_devices("k", "s", "eu", factory=lambda **kwargs: cloud)


def test_the_vault_comes_before_the_environment(vault, monkeypatch):
    monkeypatch.setenv("ROBOT_KEY", "from-env")
    robot = Device(id="r", name="R", provider="lefant", dev_id="d", token_env="ROBOT_KEY")
    assert base.device_secret(robot, "the key") == "from-env"
    vault["home/tuya/d"] = "from-vault"
    assert base.device_secret(robot, "the key") == "from-vault"


def test_a_secret_that_was_not_saved_is_an_error(monkeypatch):
    def locked():
        raise RuntimeError("locked")

    monkeypatch.setattr(base, "_vault", locked)
    with pytest.raises(NotConfigured):
        base.store_secret("home/x/y", "secret")
    assert base.vault_secret("home/x/y") == ""
