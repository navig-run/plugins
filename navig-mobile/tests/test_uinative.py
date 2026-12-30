"""adb-native uiautomator tests — dump → refs → hands, with no device attached."""

from __future__ import annotations

from pathlib import Path

import pytest

from navig_mobile.engine.base import DeviceError

SAMPLE_XML = """<?xml version='1.0' encoding='UTF-8'?>
<hierarchy rotation="0">
  <node class="android.widget.FrameLayout" text="" bounds="[0,0][1080,1920]" package="com.foo">
    <node class="android.widget.TextView" text="Settings" resource-id="com.foo:id/title"
          bounds="[24,80][300,140]" package="com.foo" clickable="false" enabled="true" />
    <node class="android.widget.EditText" text="hello" resource-id="com.foo:id/query"
          bounds="[24,160][600,240]" package="com.foo" clickable="true" enabled="true"
          focusable="true" />
    <node class="android.widget.Button" text="Search" content-desc="Search button"
          resource-id="com.foo:id/go" bounds="[620,160][900,240]" package="com.foo"
          clickable="true" enabled="true" />
    <node class="android.view.View" text="" bounds="[0,0][0,0]" package="com.foo" />
    <node class="android.widget.FrameLayout" text="" bounds="[0,400][1080,1500]"
          package="com.foo" scrollable="true" clickable="false" enabled="true" />
  </node>
</hierarchy>
"""


def test_parse_assigns_refs_to_actionable_nodes_only():
    from navig_mobile.engine.android import uinative

    nodes = uinative._parse(SAMPLE_XML)
    refs = {n.ref for n in nodes if n.ref}
    assert refs == {"@e1", "@e2", "@e3", "@e4"}  # text, edit, button, scrollable
    # the zero-area view is dropped entirely
    assert all(n.bounds != (0, 0, 0, 0) for n in nodes)
    # Editable is inferred from the class, not from a (missing) attribute
    edit = next(n for n in nodes if n.ref == "@e2")
    assert edit.editable is True and edit.text == "hello"


def test_center_math():
    from navig_mobile.engine.android import uinative

    nodes = uinative._parse(SAMPLE_XML)
    search = next(n for n in nodes if n.label == "Search")
    assert search.center == ((620 + 900) // 2, (160 + 240) // 2)


def test_find_by_text_desc_ref_and_exact():
    from navig_mobile.engine.android import uinative

    nodes = uinative._parse(SAMPLE_XML)
    assert [n.ref for n in uinative.find(nodes, "sett")] == ["@e1"]
    assert [n.ref for n in uinative.find(nodes, "Search button")] == ["@e3"]  # auto sees desc
    assert [n.ref for n in uinative.find(nodes, "Search button", by="text")] == []
    assert [n.ref for n in uinative.find(nodes, "Search button", by="desc")] == ["@e3"]
    assert [n.ref for n in uinative.find(nodes, "@e2")] == ["@e2"]
    assert uinative.find(nodes, "Search", exact=True) == [n for n in nodes if n.ref == "@e3"]
    assert uinative.by_ref(nodes, "e3").label == "Search"


def test_by_ref_missing_is_actionable():
    from navig_mobile.engine.android import uinative

    nodes = uinative._parse(SAMPLE_XML)
    with pytest.raises(DeviceError) as exc:
        uinative.by_ref(nodes, "@e99")
    assert "re-run `dump`" in str(exc.value)


# ── dump: retries and the idle-state trap ────────────────────────────────────

def test_dump_pulls_and_parses(monkeypatch):
    from navig_mobile.engine.android import adb, uinative

    monkeypatch.setattr(adb, "shell", lambda serial, cmd, timeout=30: (
        0, "UI hierchary dumped to: /sdcard/navig_ui.xml"))

    def fake_run(args, *, serial=None, timeout=30):
        Path(args[2]).write_text(SAMPLE_XML, encoding="utf-8")
        return 0, "1 file pulled"

    monkeypatch.setattr(adb, "run", fake_run)
    nodes = uinative.dump("emulator-5554")
    assert any(n.label == "Settings" for n in nodes)


def test_dump_idle_state_error_explains_the_trap(monkeypatch):
    from navig_mobile.engine.android import adb, uinative

    monkeypatch.setattr(adb, "shell", lambda serial, cmd, timeout=30: (
        0, "ERROR: could not get idle state."))
    monkeypatch.setattr(uinative.time, "sleep", lambda s: None)
    with pytest.raises(DeviceError) as exc:
        uinative.dump("emulator-5554")
    message = str(exc.value)
    assert "never went idle" in message
    assert "ui snapshot" in message


# ── hands ────────────────────────────────────────────────────────────────────

@pytest.fixture
def recorded(monkeypatch):
    calls: list[str] = []

    def fake_shell(serial, cmd, timeout=30):
        calls.append(cmd)
        if cmd.startswith("wm size"):
            return 0, "Physical size: 1080x1920"
        return 0, ""

    from navig_mobile.engine.android import adb

    monkeypatch.setattr(adb, "shell", fake_shell)
    return calls


def test_tap_and_key(recorded):
    from navig_mobile.engine.android import uinative

    uinative.tap("emulator-5554", 10, 20)
    uinative.key("emulator-5554", "back")
    uinative.key("emulator-5554", "187")
    assert recorded == ["input tap 10 20", "input keyevent 4", "input keyevent 187"]


def test_key_unknown_lists_names(recorded):
    from navig_mobile.engine.android import uinative

    with pytest.raises(DeviceError) as exc:
        uinative.key("emulator-5554", "hyperdrive")
    assert "Unknown key" in str(exc.value) and "back" in str(exc.value)


def test_type_text_escapes_spaces(recorded):
    from navig_mobile.engine.android import uinative

    uinative.type_text("emulator-5554", "hello world")
    assert recorded == ["input text hello%sworld"]  # % is shell-safe, so unquoted


def test_type_text_refuses_non_ascii(recorded):
    from navig_mobile.engine.android import uinative

    with pytest.raises(DeviceError) as exc:
        uinative.type_text("emulator-5554", "привет")
    assert "ASCII-only" in str(exc.value)
    assert recorded == []  # nothing typed, nothing silently lost


def test_scroll_uses_screen_size(recorded):
    from navig_mobile.engine.android import uinative

    uinative.scroll("emulator-5554", "down", percent=0.5)
    assert recorded[0] == "wm size"
    assert recorded[1].startswith("input swipe 540 ")  # centre column of 1080x1920


def test_foreground_parse(monkeypatch):
    from navig_mobile.engine.android import adb, uinative

    monkeypatch.setattr(adb, "shell", lambda serial, cmd, timeout=30: (
        0, "  mCurrentFocus=Window{abc u0 com.foo/.MainActivity}\n"))
    assert uinative.foreground("emulator-5554") == "Window{abc u0 com.foo/.MainActivity}"
