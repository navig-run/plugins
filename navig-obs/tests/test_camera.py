"""`navig obs camera`: presets, lock, restore — against a fake camera."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_obs.camera.uvc import Control
from navig_obs.commands import camera as cmd
from navig_obs.commands.obs import obs_app

runner = CliRunner()


class FakeCam:
    name = "Fake Cam"

    def __init__(self):
        self.c = {
            "brightness": Control("brightness", 50, False, 0, 100, 1, 50, False),
            "sharpness": Control("sharpness", 50, False, 0, 100, 1, 50, False),
            "white_balance": Control("white_balance", 5915, True, 2000, 10000, 1, 6400, True),
            "focus": Control("focus", 74, True, 0, 100, 1, 50, True),
            "zoom": Control("zoom", 150, False, 100, 400, 1, 100, False),
        }

    def read(self, n):
        return self.c.get(n)

    def read_all(self):
        return dict(self.c)

    def write(self, n, value=None, *, auto=False):
        c = self.c[n]
        v = c.value if value is None else max(c.min, min(c.max, int(value)))
        self.c[n] = Control(n, v, auto, c.min, c.max, c.step, c.default, c.can_auto)
        return self.c[n]


def test_lock_freezes_exactly_what_auto_chose():
    cam = FakeCam()
    assert cmd.lock(cam) == ["white_balance 5915", "focus 74"]
    assert not cam.c["white_balance"].auto and cam.c["white_balance"].value == 5915
    assert cmd.lock(cam) == []  # already manual: nothing to do


def test_schema_preset_sets_the_look_and_locks():
    cam = FakeCam()
    changed = cmd.apply_preset(cam, "schema")
    assert cam.c["sharpness"].value == 35
    assert cam.c["brightness"].value == 54
    assert not cam.c["focus"].auto
    assert "sharpness 35" in changed


def test_lowlight_hands_white_balance_and_focus_back_to_auto():
    cam = FakeCam()
    cmd.lock(cam)
    cmd.apply_preset(cam, "lowlight")
    assert cam.c["white_balance"].auto and cam.c["focus"].auto


def test_factory_resets_but_never_moves_the_framing():
    cam = FakeCam()
    cam.write("brightness", 70)
    cmd.apply_preset(cam, "factory")
    assert cam.c["brightness"].value == 50
    assert cam.c["zoom"].value == 150  # pan/tilt/zoom are the framing: untouched


def test_preset_then_restore_round_trip(tmp_path, monkeypatch):
    cam = FakeCam()
    monkeypatch.setattr(cmd, "_cam", lambda name: cam)
    monkeypatch.setattr(cmd, "_state_file", lambda: tmp_path / "prev.json")
    res = runner.invoke(obs_app, ["camera", "preset", "schema"])
    assert res.exit_code == 0, res.output
    assert cam.c["sharpness"].value == 35
    saved = json.loads((tmp_path / "prev.json").read_text(encoding="utf-8"))
    assert saved["controls"]["sharpness"]["value"] == 50
    res = runner.invoke(obs_app, ["camera", "restore"])
    assert res.exit_code == 0, res.output
    assert cam.c["sharpness"].value == 50
    assert cam.c["white_balance"].auto is True


def test_unknown_preset_is_refused():
    res = runner.invoke(obs_app, ["camera", "preset", "cinematic"])
    assert res.exit_code == 2


@pytest.mark.parametrize("hexval", [cmd.GRADE["color_multiply"]])
def test_the_grade_pulls_green_down_and_keeps_red(hexval):
    r, g, b = hexval & 0xFF, (hexval >> 8) & 0xFF, (hexval >> 16) & 0xFF
    assert g < r and g < b and r == 0xFF  # the LED's green cast out; skin red intact


# ── the mic (pure parts) ─────────────────────────────────────────────────────
from navig_obs.commands import mic as mic_cmd  # noqa: E402

DEVICES = [("Default", "default"), ("Line (RODE AI-1)", "{r}"),
           ("Headset Microphone (2- A50 Mic)", "{h}"), ("Line (2- A50 Stream Out)", "{s}")]


def test_mic_aliases_pick_the_studio_mic_and_the_headset():
    assert mic_cmd.resolve("big", DEVICES) == ("Line (RODE AI-1)", "{r}")
    assert mic_cmd.resolve("headset", DEVICES) == ("Headset Microphone (2- A50 Mic)", "{h}")
    assert mic_cmd.resolve("Line (2- A50", DEVICES)[1] == "{s}"
    assert mic_cmd.resolve("nothing", DEVICES) is None
    assert mic_cmd.resolve("default", DEVICES) == ("Default", "default")  # an exact name still works


def test_peak_db():
    assert round(mic_cmd.peak_db([[0.0, 0.5, 0.0], [0.0, 0.25, 0.0]]), 1) == -6.0
    assert mic_cmd.peak_db([]) == -120.0


def test_relock_rejudges_then_locks():
    cam = FakeCam()
    cmd.lock(cam)  # locked at the old light
    slept = []
    out = cmd.relock(cam, settle_s=2, sleep=slept.append)
    assert slept == [2]
    assert out == ["white_balance 5915", "focus 74"]  # auto for a moment, then locked again
    assert not cam.c["white_balance"].auto


def test_day_mode_has_a_neutral_grade_and_night_pulls_green():
    day, night = cmd.MODES["day"]["grade"], cmd.MODES["night"]["grade"]
    assert day["color_multiply"] == 0xFFFFFFFF  # no green pull under a warm lamp
    assert (night["color_multiply"] >> 8) & 0xFF < 0xFF


def test_mode_command_sets_camera_and_grade(monkeypatch, tmp_path):
    cam = FakeCam()
    monkeypatch.setattr(cmd, "_cam", lambda name: cam)
    monkeypatch.setattr(cmd, "_state_file", lambda: tmp_path / "prev.json")
    monkeypatch.setattr(cmd, "SETTLE_S", 0)
    graded = []
    monkeypatch.setattr(cmd, "apply_grade", lambda s: graded.append(s) or "")
    res = runner.invoke(obs_app, ["camera", "mode", "day"])
    assert res.exit_code == 0, res.output
    assert cam.c["brightness"].value == 50 and graded == [cmd.MODES["day"]["grade"]]
    assert runner.invoke(obs_app, ["camera", "mode", "dusk"]).exit_code == 2
