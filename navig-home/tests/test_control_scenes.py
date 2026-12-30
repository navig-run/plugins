"""The shared control vocabulary and scene execution — no provider, no network."""

from __future__ import annotations

import pytest

from navig_home import control, paths, scenes
from navig_home.errors import NotFound, SceneError, UsageError
from navig_home.inventory import Device
from navig_home.providers.base import ProviderError


def _device(**overrides) -> Device:
    data = {
        "id": "desk-lamp",
        "name": "Desk lamp",
        "room": "office",
        "kind": "light",
        "provider": "govee",
        "address": "192.0.2.10",
        "capabilities": ["power", "toggle", "brightness", "color", "color_temp"],
    }
    data.update(overrides)
    return Device(**data)


# ── assignments ──────────────────────────────────────────────────────────


def test_assignments_are_parsed_and_normalized():
    command = control.parse_assignments([
        "brightness=40", "color=#ff8800", "temp=2700", "target_temp=22.5",
        "mode=cool", "fan=auto", "humidity=55", "dp.1=true", "dp.3=auto",
    ])
    assert command["brightness"] == 40
    assert command["color"] == "#ff8800"
    assert command["color_temp"] == 2700
    assert command["target_temp"] == 22.5
    assert command["mode"] == "cool"
    assert command["fan"] == "auto"
    assert command["humidity"] == 55
    assert command["dp"] == {"1": True, "3": "auto"}


def test_aliases_map_onto_the_same_key():
    assert control.parse_assignments(["colour=#fff"])["color"] == "#fff"
    assert control.parse_assignments(["speed=turbo"])["fan"] == "turbo"
    assert control.parse_assignments(["fan_speed=quiet"])["fan"] == "quiet"


def test_a_pair_without_equals_is_actionable():
    with pytest.raises(UsageError) as excinfo:
        control.parse_assignments(["brightness"])
    assert "key=value" in str(excinfo.value)


def test_an_unknown_setting_lists_the_supported_keys():
    with pytest.raises(UsageError) as excinfo:
        control.parse_assignments(["loudness=11"])
    assert "brightness" in excinfo.value.hint
    assert "dp.<n>" in excinfo.value.hint


def test_out_of_range_values_are_refused_not_clamped():
    with pytest.raises(UsageError) as excinfo:
        control.parse_assignments(["brightness=140"])
    assert "between 0 and 100" in str(excinfo.value)


def test_a_bad_colour_is_refused_before_any_io():
    with pytest.raises(UsageError) as excinfo:
        control.parse_assignments(["color=nope"])
    assert "#rrggbb" in excinfo.value.hint


def test_an_empty_assignment_list_is_a_usage_error():
    with pytest.raises(UsageError):
        control.parse_assignments([])


def test_capabilities_are_checked_against_the_inventory():
    device = _device(capabilities=["power"])
    with pytest.raises(UsageError) as excinfo:
        control.settings(device, {"brightness": 40})
    assert "--capability brightness" in excinfo.value.hint


def test_raw_datapoints_are_allowed_on_tuya_only():
    tuya_device = _device(id="plug", kind="switch", provider="tuya",
                          capabilities=["power"], dev_id="d", token_env="K")
    control.check_capabilities(tuya_device, {"dp": {"1": True}})
    with pytest.raises(UsageError):
        control.check_capabilities(_device(), {"dp": {"1": True}})


# ── dispatch ─────────────────────────────────────────────────────────────


def test_settings_dispatches_to_the_provider(monkeypatch):
    seen = {}
    monkeypatch.setattr(control._providers, "apply",
                        lambda device, command: seen.update(device=device.id, command=command)
                        or {"sent": sorted(command)})
    payload = control.settings(_device(), {"brightness": 40})
    assert payload["ok"] is True
    assert payload["provider"] == "govee"
    assert payload["command"] == {"brightness": 40}
    assert seen == {"device": "desk-lamp", "command": {"brightness": 40}}


def test_power_requires_the_power_capability(monkeypatch):
    monkeypatch.setattr(control._providers, "power", lambda device, on: {"power": on})
    with pytest.raises(UsageError):
        control.power(_device(capabilities=["brightness"]), True)
    payload = control.power(_device(), True)
    assert payload["action"] == "on"
    assert payload["result"] == {"power": True}


def test_vacuum_rejects_unknown_actions(monkeypatch):
    monkeypatch.setattr(control._providers, "vacuum_action",
                        lambda device, action: {"action": action})
    with pytest.raises(UsageError) as excinfo:
        control.vacuum(_device(kind="vacuum", capabilities=["vacuum"]), "explode")
    assert "start" in excinfo.value.hint


def test_vacuum_requires_the_vacuum_capability(monkeypatch):
    monkeypatch.setattr(control._providers, "vacuum_action",
                        lambda device, action: {"action": action})
    with pytest.raises(UsageError) as excinfo:
        control.vacuum(_device(kind="vacuum", capabilities=["power"]), "start")
    assert "--capability vacuum" in excinfo.value.hint


def test_climate_dispatches_one_field(monkeypatch):
    seen = {}
    monkeypatch.setattr(control._providers, "apply",
                        lambda device, command: seen.update(command=command) or {})
    payload = control.climate(
        _device(id="ac", kind="climate", provider="ha", entity_id="climate.ac",
                capabilities=["target_temp", "mode", "fan"]),
        "temp", "22.5")
    assert payload["command"] == {"target_temp": 22.5}
    assert seen["command"] == {"target_temp": 22.5}


def test_climate_refuses_another_kind():
    with pytest.raises(UsageError) as excinfo:
        control.climate(_device(), "temp", "22")
    assert "not climate equipment" in str(excinfo.value)


def test_snapshot_reports_an_unconfigured_provider_without_raising():
    row = control.snapshot(_device(id="ac", kind="climate", provider="ha",
                                   entity_id="climate.ac"))
    assert row["ok"] is False
    assert row["ready"] is False
    assert "not configured" in row["error"]
    assert "HA_URL" in row["hint"]


def test_snapshot_captures_a_provider_failure(monkeypatch):
    monkeypatch.setenv("HA_URL", "http://ha.local:8123")
    monkeypatch.setenv("HA_TOKEN", "token")
    monkeypatch.setattr(control._providers, "state",
                        lambda device: (_ for _ in ()).throw(
                            ProviderError("boom", "fix it")))
    row = control.snapshot(_device(id="ac", kind="climate", provider="ha",
                                   entity_id="climate.ac"))
    assert row["ok"] is False
    assert row["error"] == "boom"
    assert row["hint"] == "fix it"


# ── scene definitions ────────────────────────────────────────────────────


SCENE_YAML = """
version: 1
scenes:
  - name: evening
    label: Evening
    description: Lamps down, vacuum home, one line
    steps:
      - device: desk-lamp
        power: on
      - device: desk-lamp
        set: {brightness: 20}
      - device: aspirateur
        vacuum: dock
      - speak: "Good evening"
      - delay: 0
      - scene: bed
  - name: bed
    steps:
      - device: desk-lamp
        power: off
"""


def _write_scenes(text: str = SCENE_YAML) -> None:
    paths.ensure_dir()
    paths.scenes_path().write_text(text, encoding="utf-8")


def _devices() -> list[Device]:
    return [
        _device(),
        _device(id="aspirateur", name="Aspirateur", kind="vacuum", provider="manual",
                capabilities=["power", "vacuum"]),
    ]


def test_scenes_load_and_describe_themselves():
    _write_scenes()
    loaded = scenes.load()
    assert [scene.name for scene in loaded] == ["evening", "bed"]
    assert loaded[0].label == "Evening"
    assert len(loaded[0].steps) == 6
    assert loaded[0].as_dict()["steps"] == 6


def test_a_missing_scenes_file_is_empty_not_an_error():
    assert scenes.load() == []


def test_a_scene_with_two_actions_is_rejected():
    with pytest.raises(SceneError) as excinfo:
        scenes.parse_step({"device": "x", "power": "on", "set": {}}, scene_name="s", index=1)
    assert "exactly one action" in str(excinfo.value)


def test_a_set_step_needs_a_device():
    with pytest.raises(SceneError) as excinfo:
        scenes.parse_step({"set": {"brightness": 20}}, scene_name="s", index=1)
    assert "device" in excinfo.value.hint


def test_an_empty_set_is_rejected():
    with pytest.raises(SceneError):
        scenes.parse_step({"device": "x", "set": {}}, scene_name="s", index=1)


def test_bad_delays_and_vacuum_actions_are_rejected():
    with pytest.raises(SceneError):
        scenes.parse_step({"delay": 600}, scene_name="s", index=1)
    with pytest.raises(SceneError):
        scenes.parse_step({"device": "vac", "vacuum": "explode"}, scene_name="s", index=1)


def test_scene_lookup_matches_name_and_unique_fragment():
    _write_scenes()
    loaded = scenes.load()
    assert scenes.find(loaded, "evening").name == "evening"
    assert scenes.find(loaded, "eve").name == "evening"
    with pytest.raises(NotFound):
        scenes.find(loaded, "morning")


def test_scene_yaml_without_a_name_is_rejected():
    _write_scenes("version: 1\nscenes:\n  - steps: [{device: x, power: on}]\n")
    with pytest.raises(SceneError) as excinfo:
        scenes.load()
    assert "no name" in str(excinfo.value)


def test_run_scene_executes_every_step_in_order():
    _write_scenes()
    loaded = scenes.load()
    calls: list[tuple[str, str, object]] = []

    def executor(device, step):
        calls.append((device.id, step.action, step.value))
        return {"action": step.action}

    spoken: list[tuple[str, str]] = []
    result = scenes.run_scene(
        loaded[0], _devices(), scenes=loaded, executor=executor,
        speaker=lambda text, room="": spoken.append((text, room)),
        sleep=lambda seconds: None,
    )
    assert result.ok is True
    assert calls == [
        ("desk-lamp", "power", True),
        ("desk-lamp", "set", {"brightness": 20}),
        ("aspirateur", "vacuum", "dock"),
        ("desk-lamp", "power", False),
    ]
    assert spoken == [("Good evening", "")]
    assert len(result.steps) == 6
    assert result.steps[-1].action == "scene"


def test_a_dry_run_touches_nothing():
    _write_scenes()
    loaded = scenes.load()

    def explode(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("the executor ran during a dry run")

    result = scenes.run_scene(loaded[0], _devices(), scenes=loaded,
                              executor=explode, speaker=explode,
                              sleep=explode, dry_run=True)
    assert result.ok is True
    assert result.dry_run is True
    assert all("would" in step.detail for step in result.steps)


def test_a_failed_step_stops_the_run_and_reports_the_hint():
    _write_scenes()
    loaded = scenes.load()

    def executor(device, step):
        raise ProviderError("provider refused", "check the token")

    result = scenes.run_scene(loaded[0], _devices(), scenes=loaded, executor=executor,
                              speaker=lambda *a, **k: None, sleep=lambda s: None)
    assert result.ok is False
    assert result.failures == 1
    assert len(result.steps) == 1
    assert result.steps[0].hint == "check the token"


def test_keep_going_runs_the_following_steps():
    _write_scenes()
    loaded = scenes.load()
    calls: list[tuple[str, str]] = []

    def executor(device, step):
        calls.append((device.id, step.action))
        if len(calls) == 1:
            raise ProviderError("first fails")
        return {"action": step.action}

    result = scenes.run_scene(loaded[0], _devices(), scenes=loaded, executor=executor,
                              speaker=lambda *a, **k: None, sleep=lambda s: None,
                              keep_going=True)
    assert result.ok is False
    assert len(result.steps) == 6
    assert calls == [
        ("desk-lamp", "power"),
        ("desk-lamp", "set"),
        ("aspirateur", "vacuum"),
        ("desk-lamp", "power"),
    ]


def test_a_nested_scene_cycle_is_detected():
    _write_scenes("""
version: 1
scenes:
  - name: a
    steps: [{scene: b}]
  - name: b
    steps: [{scene: a}]
""")
    loaded = scenes.load()

    def executor(device, step):  # pragma: no cover - never reached
        raise AssertionError("a cycle should be caught before any device action")

    result = scenes.run_scene(loaded[0], _devices(), scenes=loaded, executor=executor,
                              speaker=lambda *a, **k: None, sleep=lambda s: None)
    assert result.ok is False
    assert "cycle" in result.steps[0].error


def test_the_default_executor_maps_steps_onto_control(monkeypatch):
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(control, "power", lambda device, on: calls.append(("power", on)) or {})
    monkeypatch.setattr(control, "settings",
                        lambda device, command: calls.append(("settings", command)) or {})
    monkeypatch.setattr(control, "vacuum",
                        lambda device, action: calls.append(("vacuum", action)) or {})
    device = _device()
    scenes.default_executor(device, scenes.Step(action="power", value=False))
    scenes.default_executor(device, scenes.Step(action="set", value={"brightness": 20}))
    scenes.default_executor(device, scenes.Step(action="vacuum", value="dock"))
    assert calls == [("power", False), ("settings", {"brightness": 20}),
                     ("vacuum", "dock")]
