"""Layers, layouts and the live map: name-based, never OBS groups."""

from __future__ import annotations

import pytest
import typer

from navig_obs.commands import air, studio_layers as sl


class FakeObs:
    def __init__(self, scenes=None, inputs=(), collection="SCHEMA BROADCAST (en)", windows=()):
        self.scenes = scenes or {}
        self.inputs = list(inputs)
        self.collection = collection
        self.windows = list(windows)
        self.sent: list[tuple[str, dict]] = []

    def request(self, rtype, data=None):
        data = data or {}
        self.sent.append((rtype, data))
        if rtype == "GetSceneItemList":
            return {"sceneItems": self.scenes[data["sceneName"]]}
        if rtype == "GetSceneList":
            return {"scenes": [{"sceneName": n} for n in self.scenes]}
        if rtype == "GetCurrentProgramScene":
            return {"currentProgramSceneName": next(iter(self.scenes))}
        if rtype == "SetSceneItemEnabled":
            for it in self.scenes[data["sceneName"]]:
                if it["sceneItemId"] == data["sceneItemId"]:
                    it["sceneItemEnabled"] = data["sceneItemEnabled"]
            return {}
        if rtype == "GetInputList":
            return {"inputs": [{"inputName": n} for n in self.inputs]}
        if rtype == "GetSceneCollectionList":
            return {"currentSceneCollectionName": self.collection}
        if rtype == "GetInputPropertiesListPropertyItems":
            return {"propertyItems": [{"itemName": n, "itemValue": v} for n, v in self.windows]}
        return {}


def items(*names, on=True):
    return [{"sceneItemId": i + 1, "sourceName": n, "sceneItemEnabled": on} for i, n in enumerate(names)]


def test_layers_match_by_name_and_overlay_suffix():
    assert sl.in_layer("cam", "Camera 1")
    assert sl.in_layer("hud", "04 Grid Control · Overlay")
    assert sl.in_layer("bg", "SCHEMA · Map") and sl.in_layer("map", "SCHEMA · Map")
    assert sl.in_layer("bg", "Window · Left")
    assert not sl.in_layer("cam", "Grid Pigeon")
    assert not sl.in_layer("hud", "Camera 1")


def test_bg_takes_every_texture_the_installer_adds():
    assert sl.in_layer("bg", "SCHEMA · Texture")
    assert sl.in_layer("bg", "SCHEMA · Texture · Tracking")
    assert not sl.in_layer("cam", "SCHEMA · Texture · Tracking")
    assert not sl.in_layer("bg", "Camera SCHEMA · Texture")


def test_set_layer_touches_only_that_layer_and_only_what_changes():
    obs = FakeObs({"04 Grid Control": items("SCHEMA · Map", "Camera 1", "04 Grid Control · Overlay", "Grid Pigeon")})
    assert sl.set_layer(obs, "cam", False, ["04 Grid Control"]) == 1
    sc = {i["sourceName"]: i["sceneItemEnabled"] for i in obs.scenes["04 Grid Control"]}
    assert sc == {"SCHEMA · Map": True, "Camera 1": False, "04 Grid Control · Overlay": True, "Grid Pigeon": True}
    assert sl.set_layer(obs, "cam", False, ["04 Grid Control"]) == 0, "already off: nothing sent"


def test_all_scenes():
    obs = FakeObs({"a": items("Grid Pigeon"), "b": items("Grid Pigeon", "Camera 1")})
    assert sl._scenes(obs, None, True) == ["a", "b"]
    assert sl.set_layer(obs, "cast", False, sl._scenes(obs, None, True)) == 2


def test_pick_window_exact_beats_ambiguous_and_none_fails():
    wins = [("Windows Terminal", "t:1"), ("Terminal settings", "t:2"), ("Google Chrome", "c:1")]
    assert sl.pick_window(wins, "chrome") == ("Google Chrome", "c:1")
    with pytest.raises(typer.Exit):
        sl.pick_window(wins, "terminal")
    with pytest.raises(typer.Exit):
        sl.pick_window(wins, "slack")
    assert sl.pick_window(wins + [("terminal", "t:3")], "terminal") == ("terminal", "t:3")


def test_stage_url_is_muted_and_portrait_on_a_phone_canvas():
    assert sl.stage_url_for("https://s.example/broadcast?key=k", False) == "https://s.example/broadcast?key=k&sound=0"
    assert sl.stage_url_for("https://s.example/broadcast?key=k", True).endswith("&sound=0&portrait=1")


def test_refresh_stage(monkeypatch):
    calls = []

    def fake_http(method, path, *, token=None, body=None):
        calls.append((path, token))
        return {"stageUrl": "https://s.example/broadcast?key=k", "key": "k"}

    monkeypatch.setattr(air, "http", fake_http)
    obs = FakeObs(inputs=["SCHEMA · Map"], collection="SCHEMA BROADCAST MOBILE (fr)")
    assert sl.refresh_stage(obs, "tok") == "ok"
    sent = [d for t, d in obs.sent if t == "SetInputSettings"][0]
    assert sent == {"inputName": "SCHEMA · Map",
                    "inputSettings": {"url": "https://s.example/broadcast?key=k&sound=0&portrait=1"}}
    assert calls == [("/api/broadcaster/stage", "tok")]

    assert sl.refresh_stage(FakeObs(inputs=["Camera 1"]), "tok") == "no-source"
    monkeypatch.setattr(air, "http", lambda *a, **k: {"stageUrl": "x", "key": None})
    assert sl.refresh_stage(FakeObs(inputs=["SCHEMA · Map"]), "tok") == "no-key"


def test_commands_are_registered():
    from typer.testing import CliRunner

    from navig_obs.commands.obs import obs_app

    r = CliRunner()
    for args in (["stage", "--help"], ["layer", "--help"], ["layout", "--help"], ["camera", "fx", "--help"],
                 ["air", "watch", "--help"]):
        res = r.invoke(obs_app, args)
        assert res.exit_code == 0, (args, res.output)
    out = r.invoke(obs_app, ["layer", "list", "--json"]).output
    assert "SCHEMA · Map" in out
