"""The wake-up: config, timeline, ramp run, demo, and the exact scheduling commands."""

from __future__ import annotations

import datetime

import pytest

from navig_home import paths, wake
from navig_home.errors import NotFound, NotConfigured, UsageError
from navig_home.inventory import Device
from navig_home.providers.base import ProviderError

WAKE_YAML = """
version: 1
name: Morning
times: ["07:00", "07:30"]
weekdays: [mon, tue, wed, thu, fri]
ramp_minutes: 20
brightness: 80
color: "#ffd9a0"
phrase: "Good morning"
brief: false
devices: [desk-lamp, bedside-lamp]
""".strip()


def _write(text: str) -> None:
    paths.ensure_dir()
    paths.wake_path().write_text(text, encoding="utf-8")


def _config(**overrides) -> wake.WakeConfig:
    data = wake.WakeConfig(devices=["desk-lamp"], times=["07:00"], ramp_minutes=2,
                           brightness=80, steps=3, phrases=["Good morning"])
    for key, value in overrides.items():
        setattr(data, key, value)
    return data


def _devices() -> list[Device]:
    return [
        Device(id="desk-lamp", name="Desk lamp", room="office", kind="light",
               provider="manual", capabilities=["power", "brightness", "color"]),
        Device(id="bedside-lamp", name="Bedside lamp", room="bedroom", kind="light",
               provider="manual", capabilities=["power", "brightness"]),
    ]


# ── loading ──────────────────────────────────────────────────────────────


def test_load_reads_the_full_configuration():
    _write(WAKE_YAML)
    config = wake.load()
    assert config.name == "Morning"
    assert config.times == ["07:00", "07:30"]
    assert config.weekdays == ["mon", "tue", "wed", "thu", "fri"]
    assert config.ramp_minutes == 20
    assert config.brightness == 80
    assert config.color == "#ffd9a0"
    assert config.devices == ["desk-lamp", "bedside-lamp"]
    assert config.brief == ""


def test_a_missing_config_is_an_actionable_error():
    with pytest.raises(NotConfigured) as excinfo:
        wake.load()
    assert "wake.yaml" in excinfo.value.hint
    assert "times" in excinfo.value.hint


def test_times_are_normalised_and_a_single_time_is_accepted():
    _write("version: 1\ntime: '7:5'\ndevices: [desk-lamp]\n")
    config = wake.load()
    assert config.times == ["07:05"]


def test_weekday_groups_and_names_are_accepted():
    _write("version: 1\ntimes: ['07:00']\ndays: workdays\ndevices: [desk-lamp]\n")
    assert wake.load().weekdays == ["mon", "tue", "wed", "thu", "fri"]
    _write("version: 1\ntimes: ['07:00']\nweekdays: daily\ndevices: [desk-lamp]\n")
    assert wake.load().weekdays == list(wake.WEEKDAYS)
    _write("version: 1\ntimes: ['07:00']\nweekdays: [sat, sun]\n"
           "devices: [desk-lamp]\n")
    assert wake.load().weekdays == ["sat", "sun"]


def test_an_unknown_weekday_is_rejected():
    _write("version: 1\ntimes: ['07:00']\nweekdays: [funday]\n"
           "devices: [desk-lamp]\n")
    with pytest.raises(wake.WakeError) as excinfo:
        wake.load()
    assert "funday" in str(excinfo.value)


def test_out_of_range_ramp_brightness_and_steps_are_rejected():
    for field, value in (("ramp_minutes", 500), ("brightness", 120), ("steps", 1)):
        _write(f"version: 1\ntimes: ['07:00']\n{field}: {value}\n"
               "devices: [desk-lamp]\n")
        with pytest.raises(wake.WakeError):
            wake.load()


def test_colour_and_colour_temperature_are_mutually_exclusive():
    _write("version: 1\ntimes: ['07:00']\ncolor: '#ffd9a0'\ncolor_temp: 2700\n"
           "devices: [desk-lamp]\n")
    with pytest.raises(wake.WakeError) as excinfo:
        wake.load()
    assert "not both" in str(excinfo.value)


def test_an_invalid_colour_is_rejected_and_a_bare_hex_is_normalised():
    _write("version: 1\ntimes: ['07:00']\ncolor: nope\ndevices: [desk-lamp]\n")
    with pytest.raises(wake.WakeError):
        wake.load()
    _write("version: 1\ntimes: ['07:00']\ncolor: ffd9a0\ndevices: [desk-lamp]\n")
    assert wake.load().color == "#ffd9a0"


def test_brief_true_means_navig_debrief():
    _write("version: 1\ntimes: ['07:00']\nbrief: true\ndevices: [desk-lamp]\n")
    assert wake.load().brief == "navig debrief"
    _write("version: 1\ntimes: ['07:00']\nbrief: 'navig debrief --json'\n"
           "devices: [desk-lamp]\n")
    assert wake.load().brief == "navig debrief --json"
    _write("version: 1\ntimes: ['07:00']\nbrief: false\ndevices: [desk-lamp]\n")
    assert wake.load().brief == ""


def test_a_somneo_device_is_added_to_the_device_list():
    _write("version: 1\ntimes: ['07:00']\ndevices: [desk-lamp]\n"
           "somneo: wake-light\nsomneo_alarm: alarm0\n")
    config = wake.load()
    assert config.somneo == "wake-light"
    assert "wake-light" in config.devices


def test_a_phrase_list_is_accepted():
    _write("version: 1\ntimes: ['07:00']\nphrase: ['Bonjour', 'Debout']\n"
           "devices: [desk-lamp]\n")
    assert wake.load().phrases == ["Bonjour", "Debout"]


def test_malformed_yaml_and_bad_versions_are_rejected():
    _write("times: [unclosed\n")
    with pytest.raises(wake.WakeError):
        wake.load()
    _write("version: 99\ntimes: ['07:00']\ndevices: [desk-lamp]\n")
    with pytest.raises(wake.WakeError) as excinfo:
        wake.load()
    assert "version" in str(excinfo.value)


def test_parse_time_rejects_junk():
    with pytest.raises(wake.WakeError):
        wake.parse_time("seven")
    assert wake.parse_time("07:05") == (7, 5)


# ── the timeline ─────────────────────────────────────────────────────────


def test_ramp_offsets_start_at_minus_ramp_and_end_at_zero():
    config = _config(ramp_minutes=10, steps=5)
    offsets = wake._ramp_offsets(config)
    assert offsets == [-600, -450, -300, -150, 0]


def test_plan_orders_sunrise_ramp_greeting_and_brief():
    config = _config(ramp_minutes=20, steps=3, somneo="wake-light",
                     somneo_alarm="alarm0", brief="navig debrief")
    timeline = wake.plan(config, now=datetime.datetime(2026, 10, 22, 6, 0))
    actions = [step.action for step in timeline.steps]
    assert actions == ["somneo-sunrise", "ramp", "ramp", "ramp", "speak", "brief"]
    assert timeline.steps[0].offset_seconds == -1200
    assert timeline.steps[-2].at == "07:00:00"
    assert timeline.steps[-1].offset_seconds == 5
    assert timeline.duration_seconds == 1205


def test_plan_levels_ramp_from_zero_to_the_target():
    config = _config(ramp_minutes=20, steps=5, brightness=80)
    levels = [step.detail for step in wake.plan(config).steps if step.action == "ramp"]
    assert levels[0] == "brightness 0% · colour #ffd9a0" if config.color else True
    assert levels[0].startswith("brightness 0%")
    assert levels[-1].startswith("brightness 80%")


def test_plan_with_only_a_somneo_has_no_lamp_ramp():
    config = _config(somneo="wake-light", devices=["wake-light"])
    actions = [step.action for step in wake.plan(config).steps]
    assert "ramp" not in actions
    assert actions[0] == "somneo-sunrise"


def test_format_offset_is_signed():
    assert wake.format_offset(-1200) == "T-20:00"
    assert wake.format_offset(65) == "T+01:05"
    assert wake.format_offset(0) == "T+00:00"


# ── running it ───────────────────────────────────────────────────────────


def test_run_walks_the_ramp_then_speaks(monkeypatch):
    settings: list[tuple[str, dict]] = []
    spoken: list[str] = []
    sleeps: list[float] = []
    monkeypatch.setattr(wake.control, "settings",
                        lambda device, command: settings.append((device.id, command)))
    monkeypatch.setattr(wake.speech, "speak",
                        lambda text, **kwargs: spoken.append(text) or {"delivered": []})
    config = _config(ramp_minutes=2, steps=3)
    result = wake.run(config, _devices(), sleep=sleeps.append)
    assert result.ok is True
    assert settings == [("desk-lamp", {"brightness": 0}),
                        ("desk-lamp", {"brightness": 40}),
                        ("desk-lamp", {"brightness": 80})]
    assert spoken == ["Good morning"]
    assert sleeps == [60.0, 60.0]
    assert [step.action for step in result.steps] == ["ramp", "ramp", "ramp", "speak"]


def test_a_dry_run_touches_nothing(monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("a dry run performed I/O")

    monkeypatch.setattr(wake.control, "settings", explode)
    monkeypatch.setattr(wake.speech, "speak", explode)
    result = wake.run(_config(), _devices(), dry_run=True, sleep=explode)
    assert result.ok is True
    assert result.dry_run is True
    assert all(step.detail.startswith("would") for step in result.steps)


def test_one_failing_lamp_does_not_stop_the_others(monkeypatch):
    calls: list[str] = []

    def settings(device, command):
        calls.append(device.id)
        if device.id == "desk-lamp" and command["brightness"] == 40:
            raise ProviderError("lamp refused", "check the lamp")

    monkeypatch.setattr(wake.control, "settings", settings)
    monkeypatch.setattr(wake.speech, "speak",
                        lambda text, **kwargs: {"delivered": []})
    result = wake.run(_config(devices=["desk-lamp", "bedside-lamp"]), _devices(), sleep=lambda seconds: None)
    assert result.ok is False
    assert result.failures == 1
    assert any(step.hint == "check the lamp" for step in result.steps)
    assert "bedside-lamp" in calls


def test_a_missing_speech_channel_is_a_failed_step(monkeypatch):
    monkeypatch.setattr(wake.control, "settings", lambda device, command: None)
    monkeypatch.setattr(wake.speech, "speak",
                        lambda text, **kwargs: (_ for _ in ()).throw(
                            NotConfigured("nothing can speak", "set up TTS")))
    result = wake.run(_config(ramp_minutes=1, steps=2), _devices(),
                      sleep=lambda seconds: None)
    assert result.ok is False
    assert result.steps[-1].action == "speak"
    assert "nothing can speak" in result.steps[-1].error


def test_an_optional_brief_that_cannot_run_is_skipped_not_failed(monkeypatch):
    monkeypatch.setattr(wake.control, "settings", lambda device, command: None)
    monkeypatch.setattr(wake.speech, "speak", lambda text, **kwargs: {"delivered": []})
    config = _config(ramp_minutes=1, steps=2, brief="navig debrief")

    def broken_brief(command):
        raise wake.WakeError("the brief command 'navig' is not installed")

    result = wake.run(config, _devices(), sleep=lambda seconds: None,
                      brief_runner=broken_brief)
    assert result.ok is True
    assert result.skipped == 1
    assert result.steps[-1].detail.startswith("skipped")


def test_a_working_brief_shows_its_first_line(monkeypatch):
    monkeypatch.setattr(wake.control, "settings", lambda device, command: None)
    monkeypatch.setattr(wake.speech, "speak", lambda text, **kwargs: {"delivered": []})
    config = _config(ramp_minutes=1, steps=2, brief="navig debrief")
    result = wake.run(config, _devices(), sleep=lambda seconds: None,
                      brief_runner=lambda command: "Good morning: 3 meetings\nmore")
    assert result.steps[-1].detail == "Good morning: 3 meetings"


def test_the_somneo_sunrise_runs_when_the_provider_is_ready(monkeypatch):
    monkeypatch.setattr(wake.control, "settings", lambda device, command: None)
    monkeypatch.setattr(wake.speech, "speak", lambda text, **kwargs: {"delivered": []})
    calls: list[dict] = []

    def sunrise(device, **kwargs):
        calls.append({"device": device.id, "kwargs": kwargs})

    fake_provider = type("FakeSomneo", (), {
        "ready": staticmethod(lambda: type("R", (), {"ready": True, "detail": ""})()),
        "sunrise": staticmethod(sunrise),
    })
    monkeypatch.setattr(wake.providers, "provider_for", lambda device: fake_provider)
    config = _config(ramp_minutes=1, steps=2, somneo="wake-light")
    devices = _devices() + [Device(id="wake-light", name="Somneo", kind="light",
                                   provider="somneo", address="192.0.2.60",
                                   capabilities=["power"])]
    result = wake.run(config, devices, sleep=lambda seconds: None)
    assert result.ok is True
    assert calls and calls[0]["device"] == "wake-light"
    assert result.steps[0].action == "somneo-sunrise"


def test_a_missing_somneo_package_degrades_to_a_skipped_sunrise(monkeypatch):
    monkeypatch.setattr(wake.control, "settings", lambda device, command: None)
    monkeypatch.setattr(wake.speech, "speak", lambda text, **kwargs: {"delivered": []})
    fake_provider = type("FakeSomneo", (), {
        "ready": staticmethod(lambda: type("R", (), {
            "ready": False, "detail": "pysomneo not installed"})()),
        "sunrise": staticmethod(lambda device, **kwargs: None),
    })
    monkeypatch.setattr(wake.providers, "provider_for", lambda device: fake_provider)
    config = _config(ramp_minutes=1, steps=2, somneo="wake-light")
    devices = _devices() + [Device(id="wake-light", name="Somneo", kind="light",
                                   provider="somneo", address="192.0.2.60",
                                   capabilities=["power"])]
    result = wake.run(config, devices, sleep=lambda seconds: None)
    assert result.ok is True
    assert result.steps[0].skipped is True
    assert "skipped" in result.steps[0].detail


def test_no_devices_is_a_usage_error():
    config = _config(devices=[])
    with pytest.raises(UsageError) as excinfo:
        wake.run(config, _devices())
    assert "no devices" in str(excinfo.value)


def test_an_unknown_device_points_at_the_inventory():
    config = _config(devices=["ghost"])
    with pytest.raises(NotFound) as excinfo:
        wake.run(config, _devices())
    assert "navig home list" in excinfo.value.hint


# ── the 2-second demo ────────────────────────────────────────────────────


def test_the_demo_sets_lamps_to_10_then_100_and_speaks(monkeypatch):
    settings: list[int] = []
    sleeps: list[float] = []
    spoken: list[str] = []
    monkeypatch.setattr(wake.control, "settings",
                        lambda device, command: settings.append(command["brightness"]))
    monkeypatch.setattr(wake.speech, "speak",
                        lambda text, **kwargs: spoken.append(text) or {"delivered": []})
    result = wake.test(_config(), _devices(), sleep=sleeps.append)
    assert result.ok is True
    assert settings == [10, 100]
    assert sleeps == [0.5]
    assert spoken == ["Good morning"]
    assert [step.action for step in result.steps] == ["ramp", "ramp", "speak"]


# ── scheduling ───────────────────────────────────────────────────────────


def test_schedule_commands_for_a_weekday_morning():
    config = _config(times=["07:05"], weekdays=["mon", "tue", "wed", "thu", "fri"])
    payload = wake.schedule_commands(config)
    assert payload["cron"] == "5 7 * * 1,2,3,4,5"
    assert payload["cron_line"] == "5 7 * * 1,2,3,4,5 navig home wake run"
    assert "/SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 07:05" in payload["schtasks"]
    assert "/TR \"navig-home wake run\"" in payload["schtasks"]
    assert "navig cron add" in payload["navig_cron"]
    assert "--exec" in payload["navig_cron"]


def test_schedule_commands_for_every_day_use_a_wildcard():
    config = _config(times=["08:00"], weekdays=list(wake.WEEKDAYS))
    payload = wake.schedule_commands(config)
    assert payload["cron"] == "0 8 * * *"
    assert "/SC DAILY" in payload["schtasks"]
    assert "/D " not in payload["schtasks"]


def test_the_brief_runner_reports_a_missing_command(monkeypatch):
    monkeypatch.setattr(wake.shutil, "which", lambda command: None)
    with pytest.raises(wake.WakeError) as excinfo:
        wake.default_brief_runner("definitely-not-a-real-command --json")
    assert "not installed" in str(excinfo.value)


def test_the_brief_runner_executes_a_real_command():
    text = wake.default_brief_runner(
        f'"{__import__("sys").executable}" -c "print(\'brief line\')"')
    assert text.strip() == "brief line"
