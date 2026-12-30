"""`navig home lg` CLI: registration, sign-in, list, status, cycle control, watch."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from navig_home import paths
from navig_home.commands import lg as lg_cmd
from navig_home.commands.home import app
from navig_home.errors import NotConfigured
from navig_home.inventory import Device
from navig_home.providers import lg as lg_provider
from navig_home.providers.base import ProviderError

runner = CliRunner()


def _invoke(*args: str):
    return runner.invoke(app, list(args))


def _add_device(**overrides) -> Device:
    data = {
        "id": "washer",
        "name": "Washer",
        "room": "laundry",
        "kind": "washer",
        "provider": "lg",
        "dev_id": "lg-washer-id",
        "capabilities": ["power", "sensor"],
    }
    data.update(overrides)
    device = Device(**data)
    paths.ensure_dir()
    from navig_home import inventory

    inventory.add(device, replace=True)
    return device


def _state(state: str = "running", power: str = "on",
           remaining: int = 62) -> dict:
    return {
        "provider": "lg",
        "power": power,
        "state": state,
        "remaining_minutes": remaining,
        "attributes": {
            "label": state.title(),
            "state": state,
            "remaining": f"{remaining // 60}h {remaining % 60:02d}m"
                         if remaining and remaining >= 60 else f"{remaining}m",
            "remaining_minutes": remaining,
            "course": "Cotton",
            "error": "",
            "backend": "wideq",
            "kind": "washer",
        },
    }


# ── registration ─────────────────────────────────────────────────────────


def test_lg_commands_are_registered_under_navig_home():
    result = _invoke("--help")
    assert result.exit_code == 0
    assert "lg" in result.output
    help_text = _invoke("lg", "--help")
    assert help_text.exit_code == 0
    for verb in ("login", "logout", "devices", "status", "watch",
                 "start", "pause", "stop"):
        assert verb in help_text.output


def test_lg_pyproject_declares_extras():
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    body = pyproject.read_text(encoding="utf-8")
    assert 'lg = ["wideq>=1.5.0"]' in body
    assert 'lg-control = ["thinqconnect>=1.0.14"]' in body


# ── login / logout ───────────────────────────────────────────────────────


def test_login_reports_the_signed_in_account_and_session_path(monkeypatch):
    monkeypatch.setattr(lg_provider, "login", lambda *args, **kwargs: {
        "ok": True, "country": "FR", "language": "fr-FR",
        "devices": 2, "url": "https://auth.example", "session": "~/x/session.json"})
    result = _invoke("lg", "login", "--country", "FR")
    assert result.exit_code == 0, result.output
    assert "signed in to LG (FR)" in result.output
    assert "2 device(s)" in result.output
    payload = json.loads(_invoke("lg", "login", "--json").output)
    assert payload["country"] == "FR"


def test_login_failure_is_exit_2(monkeypatch):
    def broken(*args, **kwargs):
        raise NotConfigured("no browser", "run `navig home lg login` manually")

    monkeypatch.setattr(lg_provider, "login", broken)
    result = _invoke("lg", "login")
    assert result.exit_code == 2
    assert "no browser" in result.output


def test_logout_reports_whether_something_was_removed(monkeypatch):
    monkeypatch.setattr(lg_provider, "logout", lambda: {"ok": True, "removed": True,
                                                       "session": "x"})
    result = _invoke("lg", "logout")
    assert result.exit_code == 0
    assert "LG sign-in removed" in result.output
    monkeypatch.setattr(lg_provider, "logout", lambda: {"ok": True, "removed": False,
                                                       "session": "x"})
    again = _invoke("lg", "logout")
    assert "no stored LG sign-in" in again.output


# ── devices ──────────────────────────────────────────────────────────────

ROWS = [
    {"id": "lg-washer-id", "name": "Washer", "kind": "washer",
     "model": "F4WV509S2E", "type": "WASHER", "backend": "wideq"},
    {"id": "lg-dish-id", "name": "DishWasher", "kind": "dishwasher",
     "model": "XD3", "type": "DISHWASHER", "backend": "wideq"},
]


def test_devices_table_and_json(monkeypatch):
    monkeypatch.setattr(lg_provider, "devices", lambda source="auto": list(ROWS))
    text = _invoke("lg", "devices")
    assert text.exit_code == 0, text.output
    assert "Washer" in text.output
    assert "DishWasher" in text.output
    assert "--dev-id" in text.output
    payload = json.loads(_invoke("lg", "devices", "--json").output)
    assert payload["count"] == 2
    assert payload["devices"][0]["kind"] == "washer"
    assert "--source" in _invoke("lg", "devices", "--help").output


def test_devices_with_an_empty_account_says_open_the_app(monkeypatch):
    monkeypatch.setattr(lg_provider, "devices", lambda source="auto": [])
    result = _invoke("lg", "devices")
    assert result.exit_code == 0
    assert "no washer/dryer/dishwasher" in result.output


def test_devices_failure_is_exit_2(monkeypatch):
    def broken(source="auto"):
        raise NotConfigured("no sign-in", "run `navig home lg login --country FR`")

    monkeypatch.setattr(lg_provider, "devices", broken)
    result = _invoke("lg", "devices")
    assert result.exit_code == 2
    assert "lg login" in result.output


# ── status ───────────────────────────────────────────────────────────────


def test_status_table_and_json(monkeypatch):
    _add_device()
    monkeypatch.setattr(lg_provider, "state", lambda device: _state())
    text = _invoke("lg", "status", "washer")
    assert text.exit_code == 0, text.output
    assert "Running" in text.output
    assert "1h 02m" in text.output
    payload = json.loads(_invoke("lg", "status", "washer", "--json").output)
    assert payload["state"]["state"] == "running"
    assert payload["state"]["attributes"]["backend"] == "wideq"


def test_status_of_a_non_lg_device_is_exit_2():
    _add_device(id="lamp", name="Lamp", kind="light", provider="manual",
                dev_id="", capabilities=["power"])
    result = _invoke("lg", "status", "lamp")
    assert result.exit_code == 2
    assert "--provider lg" in result.output


def test_status_provider_failure_is_exit_1(monkeypatch):
    _add_device()

    def broken(device):
        raise ProviderError("LG sign-in expired", "run `navig home lg login` again")

    monkeypatch.setattr(lg_provider, "state", broken)
    result = _invoke("lg", "status", "washer")
    assert result.exit_code == 1
    assert "sign-in expired" in result.output


# ── cycle control ────────────────────────────────────────────────────────


@pytest.mark.parametrize("verb", ["start", "pause", "stop"])
def test_cycle_commands_dispatch(monkeypatch, verb):
    _add_device()
    seen: list[tuple[str, str]] = []

    def fake_control(device, action):
        seen.append((device.id, action))
        return {"ok": True, "provider": "lg", "device": device.id,
                "kind": "washer", "command": action,
                "payload": {"operation": {"washerOperationMode": action.upper()}},
                "backend": "thinqconnect", "result": {}}

    monkeypatch.setattr(lg_provider, "control", fake_control)
    result = _invoke("lg", verb, "washer")
    assert result.exit_code == 0, result.output
    assert seen == [("washer", verb)]
    assert verb.upper() in result.output
    payload = json.loads(_invoke("lg", verb, "washer", "--json").output)
    assert payload["command"] == verb


def test_cycle_without_a_pat_is_exit_2(monkeypatch):
    _add_device()
    monkeypatch.delenv(lg_provider.PAT_ENV, raising=False)

    def broken(device, action):
        raise NotConfigured("LG control needs a ThinQ Connect PAT",
                            f"set {lg_provider.PAT_ENV}")

    monkeypatch.setattr(lg_provider, "control", broken)
    result = _invoke("lg", "start", "washer")
    assert result.exit_code == 2
    assert lg_provider.PAT_ENV in result.output


# ── watch ────────────────────────────────────────────────────────────────


def _watch_env(monkeypatch, states):
    _add_device()
    queue = list(states)
    monkeypatch.setattr(lg_provider, "state",
                        lambda device: queue.pop(0) if len(queue) > 1 else queue[0])
    sleeps: list[float] = []
    monkeypatch.setattr(lg_cmd, "_sleep", sleeps.append)
    return sleeps


def test_watch_prints_state_and_a_finished_transition(monkeypatch):
    sleeps = _watch_env(monkeypatch, [
        _state("running", "on", 2), _state("finished", "on", 0)])
    result = _invoke("lg", "watch", "washer", "--count", "2")
    assert result.exit_code == 0, result.output
    assert "Running" in result.output
    assert "Finished" in result.output
    assert sleeps == [300.0]


def test_watch_raises_a_short_interval_to_the_lg_floor(monkeypatch):
    sleeps = _watch_env(monkeypatch, [_state("running"), _state("finished", "on", 0)])
    result = _invoke("lg", "watch", "washer", "--count", "2", "--interval", "15")
    assert result.exit_code == 0, result.output
    assert "300 s" in result.output
    assert "ban" in result.output
    assert sleeps == [300.0]


def test_watch_json_carries_the_effective_interval(monkeypatch):
    _watch_env(monkeypatch, [_state("running"), _state("finished", "on", 0)])
    result = _invoke("lg", "watch", "washer", "--count", "2", "--interval", "60",
                     "--json")
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["interval_seconds"] == 300.0
    assert payload["throttled"] is True
    assert len(payload["ticks"]) == 2
    assert payload["ticks"][-1]["state"] == "finished"


def test_watch_announces_the_finished_line(monkeypatch):
    _watch_env(monkeypatch, [_state("running"), _state("finished", "on", 0)])
    spoken: list[dict] = []

    def fake_announce(events, *, devices, **kwargs):
        spoken.extend([event.event for event in events])
        return [SimpleNamespace(line="Washer has finished", delivered=[])]

    monkeypatch.setattr(lg_cmd.watch, "announce", fake_announce)
    result = _invoke("lg", "watch", "washer", "--count", "2", "--announce")
    assert result.exit_code == 0
    assert "washer_finished" in spoken


def test_watch_without_the_inventory_device_is_exit_2():
    _add_device()
    result = _invoke("lg", "watch", "ghost")
    assert result.exit_code == 2
    assert "no device" in result.output


# ── add with the LG provider ─────────────────────────────────────────────


def test_add_infers_lg_kinds_and_requires_a_device_id():
    washer = _invoke("add", "Washer", "--provider", "lg", "--dev-id", "w-1")
    assert washer.exit_code == 0, washer.output
    kitchen = _invoke("add", "Kitchen DishWasher", "--provider", "lg", "--dev-id", "d-1")
    assert kitchen.exit_code == 0, kitchen.output
    dryer = _invoke("add", "Dryer", "--provider", "lg", "--dev-id", "y-1")
    assert dryer.exit_code == 0, dryer.output
    from navig_home import inventory

    kinds = {device.name: device.kind for device in inventory.load()}
    assert kinds["Washer"] == "washer"
    assert kinds["Kitchen DishWasher"] == "dishwasher"
    assert kinds["Dryer"] == "dryer"
    missing = _invoke("add", "NoId", "--provider", "lg")
    assert missing.exit_code == 2
    assert "dev_id" in missing.output


def test_status_table_shows_the_appliance_when_mixed_with_other_devices(monkeypatch):
    _add_device()
    _add_device(id="lamp", name="Lamp", kind="light", provider="manual",
                dev_id="", capabilities=["power"])
    monkeypatch.setattr(lg_provider, "ready",
                        lambda: lg_provider.Readiness("lg", True, "test", ""))
    monkeypatch.setattr(lg_provider, "state", lambda device: _state())
    result = _invoke("status")
    assert result.exit_code == 0, result.output
    assert "left 1h 02m" in result.output or "1h 02m" in result.output
    assert "Cotton" in result.output
