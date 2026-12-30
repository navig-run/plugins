"""Tests for the ``navig android`` control commands (dump/input/shell/apps/ime)."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_mobile.commands.mobile import mobile_app
from navig_mobile.engine.android import adb as adb_mod
from navig_mobile.engine.android import uinative
from navig_mobile.engine.base import DeviceInfo, Platform

runner = CliRunner()


class FakeAndroid:
    udid = "emulator-5554"
    platform = Platform.ANDROID

    def info(self) -> DeviceInfo:
        return DeviceInfo(udid=self.udid, platform=Platform.ANDROID)


@pytest.fixture
def phone(monkeypatch):
    from navig_mobile.engine.android import device as adev
    from navig_mobile.engine.ios import device as idev

    monkeypatch.setattr(adev, "ensure_available", lambda: None)
    monkeypatch.setattr(
        adev, "list_devices",
        lambda: [DeviceInfo(udid="emulator-5554", platform=Platform.ANDROID)],
    )
    monkeypatch.setattr(adev, "get_device", lambda udid: FakeAndroid())
    monkeypatch.setattr(idev, "ensure_available", lambda: None)
    monkeypatch.setattr(idev, "list_devices", lambda: [])
    return FakeAndroid()


def _node(ref: str, **kw) -> uinative.UINode:
    defaults = dict(
        ref=ref,
        class_name="android.widget.Button",
        text="Play",
        bounds=(100, 100, 300, 200),
    )
    defaults.update(kw)
    return uinative.UINode(**defaults)


# ── dump ─────────────────────────────────────────────────────────────────────

def test_dump_json_reports_nodes_and_focus(phone, monkeypatch):
    monkeypatch.setattr(uinative, "dump", lambda serial: [
        _node("@e1", clickable=True, focused=True),
        uinative.UINode(ref="@e2", class_name="android.widget.FrameLayout",
                        bounds=(0, 0, 10, 10)),
    ])
    monkeypatch.setattr(uinative, "foreground", lambda serial: "com.example/.MainActivity")
    res = runner.invoke(mobile_app, ["android", "dump", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["window"] == "com.example/.MainActivity"
    assert payload["focused"]["ref"] == "@e1"
    assert [n["ref"] for n in payload["nodes"]] == ["@e1"]


def test_dump_all_keeps_every_node(phone, monkeypatch):
    monkeypatch.setattr(uinative, "dump", lambda serial: [
        _node("@e1", clickable=True),
        uinative.UINode(ref="@e2", class_name="android.widget.FrameLayout",
                        bounds=(0, 0, 10, 10)),
    ])
    monkeypatch.setattr(uinative, "foreground", lambda serial: "")
    res = runner.invoke(mobile_app, ["android", "dump", "--all", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert [n["ref"] for n in payload["nodes"]] == ["@e1", "@e2"]


def test_dump_prints_focused_line(phone, monkeypatch):
    monkeypatch.setattr(uinative, "dump", lambda serial: [_node("@e1", focused=True)])
    monkeypatch.setattr(uinative, "foreground", lambda serial: "com.example/.Main")
    res = runner.invoke(mobile_app, ["android", "dump"])
    assert res.exit_code == 0, res.output
    assert "Focused: @e1" in res.output


# ── input ────────────────────────────────────────────────────────────────────

def test_input_tap_by_ref(phone, monkeypatch):
    node = _node("@e1", clickable=True)
    tapped = []
    monkeypatch.setattr(uinative, "dump", lambda serial: [node])
    monkeypatch.setattr(uinative, "tap_node", lambda serial, n: tapped.append(n))
    res = runner.invoke(mobile_app, ["android", "input", "tap", "--ref", "@e1"])
    assert res.exit_code == 0, res.output
    assert tapped and tapped[0] is node
    assert "Tapped @e1" in res.output


def test_input_tap_coordinate(phone, monkeypatch):
    calls = []
    monkeypatch.setattr(uinative, "tap", lambda serial, x, y: calls.append((x, y)))
    res = runner.invoke(mobile_app, ["android", "input", "tap", "320", "480"])
    assert res.exit_code == 0, res.output
    assert calls == [(320, 480)]


def test_input_tap_needs_a_target(phone):
    res = runner.invoke(mobile_app, ["android", "input", "tap"])
    assert res.exit_code == 2
    assert "Give a coordinate" in res.output


def test_input_text_ascii_passes(phone, monkeypatch):
    typed = []
    monkeypatch.setattr(uinative, "type_text", lambda serial, t: typed.append(t))
    res = runner.invoke(mobile_app, ["android", "input", "text", "hello world"])
    assert res.exit_code == 0, res.output
    assert typed == ["hello world"]


def test_input_text_refuses_non_ascii(phone, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("adb must not be called for non-ASCII text")

    monkeypatch.setattr(adb_mod, "shell", boom)
    res = runner.invoke(mobile_app, ["android", "input", "text", "привет"])
    assert res.exit_code == 1
    assert "ASCII-only" in res.output


def test_input_key_known(phone, monkeypatch):
    calls = []
    monkeypatch.setattr(adb_mod, "shell", lambda serial, cmd: (calls.append(cmd), (0, ""))[1])
    res = runner.invoke(mobile_app, ["android", "input", "key", "back"])
    assert res.exit_code == 0, res.output
    assert calls == ["input keyevent 4"]


def test_input_key_unknown_exits_1(phone, monkeypatch):
    monkeypatch.setattr(adb_mod, "shell", lambda serial, cmd: (0, ""))
    res = runner.invoke(mobile_app, ["android", "input", "key", "frobnicate"])
    assert res.exit_code == 1
    assert "Unknown key" in res.output


def test_input_swipe_and_scroll_and_erase(phone, monkeypatch):
    calls = []
    monkeypatch.setattr(
        adb_mod, "shell",
        lambda serial, cmd, **kw: (calls.append(cmd), (0, ""))[1],
    )
    for args in (
        ["android", "input", "swipe", "10", "20", "30", "40"],
        ["android", "input", "scroll", "down"],
        ["android", "input", "erase", "--count", "5"],
    ):
        res = runner.invoke(mobile_app, args)
        assert res.exit_code == 0, res.output
    joined = " || ".join(calls)
    assert "input swipe 10 20 30 40" in joined
    assert "input swipe" in joined and "input keyevent 67" in joined


# ── shell / wake / current ───────────────────────────────────────────────────

def test_android_shell_passthrough(phone, monkeypatch):
    calls = []
    monkeypatch.setattr(
        adb_mod, "shell",
        lambda serial, cmd, timeout=30: (calls.append(cmd), (0, "ro.product.model\n"))[1],
    )
    res = runner.invoke(mobile_app, ["android", "shell", "getprop ro.product.model"])
    assert res.exit_code == 0, res.output
    assert "ro.product.model" in res.output
    assert calls == ["getprop ro.product.model"]


def test_wake_sends_wakeup(phone, monkeypatch):
    calls = []
    monkeypatch.setattr(adb_mod, "shell", lambda serial, cmd: (calls.append(cmd), (0, ""))[1])
    res = runner.invoke(mobile_app, ["android", "wake", "--json"])
    assert res.exit_code == 0, res.output
    assert calls == ["input keyevent 224"]
    assert json.loads(res.output)["ok"] is True


def test_current_prints_window(phone, monkeypatch):
    monkeypatch.setattr(uinative, "foreground",
                        lambda serial: "com.example/.MainActivity")
    res = runner.invoke(mobile_app, ["android", "current"])
    assert res.exit_code == 0, res.output
    assert "com.example/.MainActivity" in res.output


# ── app control ──────────────────────────────────────────────────────────────

def test_launch_success(phone, monkeypatch):
    calls = []
    monkeypatch.setattr(
        adb_mod, "shell",
        lambda serial, cmd: (calls.append(cmd), (0, "Events injected: 1"))[1],
    )
    res = runner.invoke(mobile_app, ["android", "launch", "org.videolan.vlc"])
    assert res.exit_code == 0, res.output
    assert calls == [
        "monkey -p org.videolan.vlc -c android.intent.category.LAUNCHER 1",
    ]


def test_launch_no_activity(phone, monkeypatch):
    monkeypatch.setattr(
        adb_mod, "shell",
        lambda serial, cmd: (0, "No activities found to run, monkey aborted."),
    )
    res = runner.invoke(mobile_app, ["android", "launch", "com.nope"])
    assert res.exit_code == 1
    assert "No activities found" in res.output


def test_stop_success(phone, monkeypatch):
    calls = []
    monkeypatch.setattr(adb_mod, "shell", lambda serial, cmd: (calls.append(cmd), (0, ""))[1])
    res = runner.invoke(mobile_app, ["android", "stop", "org.videolan.vlc"])
    assert res.exit_code == 0, res.output
    assert calls == ["am force-stop org.videolan.vlc"]


def test_disabled_lists_packages(phone, monkeypatch):
    monkeypatch.setattr(
        adb_mod, "shell",
        lambda serial, cmd: (0, "package:com.b\npackage:com.a\n"),
    )
    res = runner.invoke(mobile_app, ["android", "disabled", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["packages"] == ["com.a", "com.b"]


def test_disable_success_and_failure(phone, monkeypatch):
    def fake(serial, cmd):
        if "com.good" in cmd:
            return 0, "Package com.good new state: disabled"
        return 1, "java.lang.SecurityException: Cannot disable a protected package: com.bad"

    monkeypatch.setattr(adb_mod, "shell", fake)
    res = runner.invoke(mobile_app, ["android", "disable", "com.good", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["results"][0]["ok"] is True

    res = runner.invoke(mobile_app, ["android", "disable", "com.bad"])
    assert res.exit_code == 1
    assert "SecurityException" in res.output


def test_enable_success(phone, monkeypatch):
    monkeypatch.setattr(
        adb_mod, "shell",
        lambda serial, cmd: (0, "Package com.a new state: enabled"),
    )
    res = runner.invoke(mobile_app, ["android", "enable", "com.a", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["results"][0]["ok"] is True


def test_ime_on_off_status(phone, monkeypatch):
    calls = []
    monkeypatch.setattr(adb_mod, "shell", lambda serial, cmd: (calls.append(cmd), (0, ""))[1])
    res = runner.invoke(mobile_app, ["android", "ime", "on"])
    assert res.exit_code == 0, res.output
    assert "settings put secure show_ime_with_hard_keyboard 1" in calls[-1]

    res = runner.invoke(mobile_app, ["android", "ime", "off"])
    assert res.exit_code == 0, res.output
    assert "settings put secure show_ime_with_hard_keyboard 0" in calls[-1]

    monkeypatch.setattr(
        adb_mod, "shell",
        lambda serial, cmd: (0, "0\n") if "get" in cmd else (0, ""),
    )
    res = runner.invoke(mobile_app, ["android", "ime", "status"])
    assert res.exit_code == 0, res.output
    assert res.output.strip() == "0"


def test_ime_rejects_unknown_mode(phone):
    res = runner.invoke(mobile_app, ["android", "ime", "sideways"])
    assert res.exit_code == 2
    assert "on | off | status" in res.output


# ── batch lists, clear, brightness, tcpip ────────────────────────────────────

def _record(monkeypatch, answers):
    calls = []

    def shell(serial, cmd, timeout=30):
        calls.append(cmd)
        return answers(cmd)

    monkeypatch.setattr(adb_mod, "shell", shell)
    return calls


def test_disable_from_file_previews_until_yes(phone, monkeypatch, tmp_path):
    listing = tmp_path / "list.txt"
    listing.write_text("# bloat\ncom.a\ncom.b  # trailing\ncom.a\n", encoding="utf-8")
    calls = _record(monkeypatch, lambda cmd: (0, "new state: disabled-user"))
    res = runner.invoke(mobile_app, ["android", "disable", "--from", str(listing)])
    assert res.exit_code == 0 and "would disable: com.b" in res.output and not calls
    res = runner.invoke(mobile_app, ["android", "disable", "--from", str(listing), "--yes"])
    assert res.exit_code == 0, res.output
    assert [c.split()[-1] for c in calls] == ["com.a", "com.b"]
    res = runner.invoke(mobile_app, ["android", "enable", "--from", str(tmp_path / "no")])
    assert res.exit_code == 1


def test_clear_needs_yes_and_checks_success(phone, monkeypatch):
    calls = _record(monkeypatch, lambda cmd: (0, "Failed"))
    assert runner.invoke(mobile_app, ["android", "clear", "com.a"]).exit_code == 1
    assert not calls
    assert runner.invoke(mobile_app, ["android", "clear", "com.a", "--yes"]).exit_code == 1
    assert calls == ["pm clear com.a"]


def test_brightness_reads_back(phone, monkeypatch):
    _record(monkeypatch, lambda cmd: (0, "120\n"))
    assert runner.invoke(mobile_app, ["android", "brightness"]).exit_code == 0
    assert runner.invoke(mobile_app, ["android", "brightness", "120"]).exit_code == 0
    assert runner.invoke(mobile_app, ["android", "brightness", "30"]).exit_code == 1


def test_tcpip_connects_over_wifi(phone, monkeypatch):
    import time

    from navig_mobile.engine import quest

    calls = []
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(quest, "wifi_ip", lambda run: "192.168.1.50")
    monkeypatch.setattr(adb_mod, "run",
                        lambda args, serial=None, timeout=30: (calls.append(args), (0, ""))[1])
    monkeypatch.setattr(adb_mod, "state", lambda serial: "device")
    res = runner.invoke(mobile_app, ["android", "tcpip"])
    assert res.exit_code == 0, res.output
    assert calls == [["tcpip", "5555"], ["connect", "192.168.1.50:5555"]]
    monkeypatch.setattr(adb_mod, "state", lambda serial: None)
    assert runner.invoke(mobile_app, ["android", "tcpip"]).exit_code == 1
