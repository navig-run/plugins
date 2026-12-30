"""navig-tv: key mapping, device parsing, adb invocation — with a fake adb."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_tv import adb
from navig_tv.commands import tv as tv_cli

runner = CliRunner()

DEVICES = """List of devices attached
192.0.2.12:5555      device product:AFTKA model:AFTKA device:mustang
192.0.2.10:43191     device product:gts7xlwifi model:SM_T970 device:gts7xlwifi
emulator-5554          offline
"""


@pytest.fixture(autouse=True)
def fake_adb(monkeypatch):
    calls: list[list[str]] = []

    def run(adb_bin, args, **kwargs):
        serial = kwargs.get("serial", "")
        calls.append([serial] + args)
        if args[:1] == ["devices"]:
            return DEVICES
        if args[:2] == ["shell", "getprop"]:
            return "AFTKA\n"
        if args[:2] == ["shell", "dumpsys"] and args[2] == "power":
            return "  Display Power: state=ON\n"
        if args[:2] == ["shell", "dumpsys"] and args[2] == "activity":
            return "    mResumedActivity: ActivityRecord{66f9aab u0 com.amazon.firetv.youtube/.Main t1}\n"
        if args[:2] == ["shell", "pm"]:
            return "package:com.amazon.firetv.youtube\npackage:com.netflix.ninja\n"
        return ""
    monkeypatch.setattr(adb, "_run", run)
    monkeypatch.delenv("NAVIG_TV", raising=False)
    monkeypatch.setattr(adb, "configured_serial",
                        lambda: __import__("os").environ.get("NAVIG_TV", ""))
    monkeypatch.setattr(tv_cli, "A", adb)
    monkeypatch.setattr(adb, "adb_path", lambda: "adb.exe")
    return calls


def test_devices_are_parsed_with_models():
    listed = adb.parse_devices(DEVICES)
    assert [d["serial"] for d in listed] == ["192.0.2.12:5555", "192.0.2.10:43191", "emulator-5554"]
    assert listed[0]["model"] == "AFTKA"
    assert listed[2]["state"] == "offline"


def test_a_network_tv_is_preferred_over_a_tablet(monkeypatch):
    listed = adb.parse_devices(DEVICES)
    monkeypatch.delenv("NAVIG_TV", raising=False)
    assert adb.pick_serial(listed).endswith(":5555")


def test_navig_tv_pins_the_target(monkeypatch):
    listed = adb.parse_devices(DEVICES)
    monkeypatch.setenv("NAVIG_TV", "192.0.2.10:43191")
    assert adb.pick_serial(listed) == "192.0.2.10:43191"


def test_an_unknown_pinned_device_is_actionable(monkeypatch):
    monkeypatch.setenv("NAVIG_TV", "192.0.2.99:5555")
    with pytest.raises(adb.TvError) as excinfo:
        adb.pick_serial(adb.parse_devices(DEVICES))
    assert "devices" in excinfo.value.hint


def test_key_names_map_to_keycodes_and_digits_pass_through():
    assert adb.key_name("home") == 3
    assert adb.key_name("Play-Pause") == 85
    assert adb.key_name("26") == 26
    with pytest.raises(adb.TvError) as excinfo:
        adb.key_name("teleport")
    assert "keys:" in excinfo.value.hint


def test_typing_escapes_spaces(fake_adb):
    adb.text("adb.exe", "the matrix", serial="192.0.2.12:5555")
    assert fake_adb[-1] == ["192.0.2.12:5555", "shell", "input", "text", "the%smatrix"]


def test_empty_text_is_refused():
    with pytest.raises(adb.TvError):
        adb.text("adb.exe", "   ")


def test_launching_an_app_uses_the_friendly_alias(fake_adb):
    adb.launch("adb.exe", "Netflix", serial="192.0.2.12:5555")
    assert "com.netflix.ninja" in fake_adb[-1]


def test_state_reads_screen_and_current_app(fake_adb):
    state = adb.state("adb.exe", serial="192.0.2.12:5555")
    assert state["model"] == "AFTKA"
    assert state["awake"] is True
    assert state["current_app"].startswith("com.amazon.firetv.youtube")


def test_the_cli_sends_a_key(monkeypatch, fake_adb):
    result = runner.invoke(tv_cli.app, ["key", "home", "--serial", "192.0.2.12:5555", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["key"] == "home"
    assert ["192.0.2.12:5555", "shell", "input", "keyevent", "3"] in fake_adb


def test_the_cli_status_reports_the_tv(monkeypatch, fake_adb):
    result = runner.invoke(tv_cli.app, ["status", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["tv"]["model"] == "AFTKA"


def test_volume_steps_repeat_the_key(fake_adb):
    result = runner.invoke(tv_cli.app, ["volume", "up", "3", "--serial", "192.0.2.12:5555"])
    assert result.exit_code == 0, result.output
    pressed = [call for call in fake_adb if call[-1] == "24"]
    assert len(pressed) == 3


def test_an_unknown_volume_action_fails(fake_adb):
    result = runner.invoke(tv_cli.app, ["volume", "sideways", "2", "--serial", "192.0.2.12:5555"])
    assert result.exit_code == 1


def test_connect_only_says_connected_when_the_tv_accepted(monkeypatch):
    assert runner.invoke(tv_cli.app, ["connect", "192.0.2.12"]).exit_code == 0
    waiting = DEVICES.replace("5555      device", "5555      unauthorized")
    monkeypatch.setattr(adb, "_run", lambda *a, **k: waiting)
    answer = runner.invoke(tv_cli.app, ["connect", "192.0.2.12"])
    assert answer.exit_code == 1
    assert "Always allow" in answer.output and "connected to" not in answer.output
