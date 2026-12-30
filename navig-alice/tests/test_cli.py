"""The CLI surface: test, model, setup, status and station — no subprocess, no port."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

import navig_alice.commands.alice as cli
from navig_alice import protocol
from navig_alice.config import Settings
from navig_alice.station import ActionResult, StationError

runner = CliRunner()


def _wire(monkeypatch, backend, settings: Settings | None = None) -> Settings:
    cfg = settings or Settings()
    monkeypatch.setattr(cli, "_settings", lambda: cfg)
    monkeypatch.setattr(cli, "_backend", lambda _settings: backend)
    return cfg


def _wire_station(monkeypatch, client, settings: Settings | None = None) -> Settings:
    cfg = settings or Settings(iot_token="y0_AgAAAA-token")
    monkeypatch.setattr(cli, "_settings", lambda: cfg)
    monkeypatch.setattr(cli, "_station_client", lambda _settings: client)
    return cfg


def _json(result) -> dict:
    return json.loads(result.stdout)


STATION_DEVICE = {
    "id": "station-1",
    "name": "Станция",
    "aliases": [],
    "type": "devices.types.smart_speaker.yandex.station",
    "room": "Гостиная",
    "room_id": "r1",
    "online": True,
    "capabilities": [
        {"type": "devices.capabilities.on_off",
         "state": {"instance": "on", "value": True}},
        {"type": "devices.capabilities.quasar",
         "state": {"instance": "tts", "value": {"text": ""}}},
    ],
    "properties": [],
}


# ── registration ────────────────────────────────────────────────────────────


def test_the_promised_top_level_commands_are_registered():
    names = {command.name for command in cli.app.registered_commands}
    assert {"model", "test", "serve", "setup", "status"} <= names


def test_the_promised_station_commands_are_registered():
    names = {command.name for command in cli.station_app.registered_commands}
    assert {"devices", "status", "on", "off", "speak", "command"} <= names


# ── test ────────────────────────────────────────────────────────────────────


def test_test_prints_a_valid_dialogs_response(monkeypatch, fake_backend):
    backend = fake_backend()
    _wire(monkeypatch, backend)
    result = runner.invoke(cli.app, ["test", "включи лампу"])
    assert result.exit_code == 0, result.output
    response = _json(result)
    assert protocol.validate_response(response) == []
    assert ("device", "on", "лампу") in backend.calls
    assert "Включил лампу" in response["response"]["text"]


def test_test_unknown_phrase_prints_the_fallback_response(monkeypatch, fake_backend):
    backend = fake_backend()
    _wire(monkeypatch, backend)
    result = runner.invoke(cli.app, ["test", "сделай сэндвич"])
    assert result.exit_code == 0, result.output
    response = _json(result)
    assert response["response"]["end_session"] is False
    assert backend.calls == []


def test_test_summary_is_human_readable(monkeypatch, fake_backend):
    _wire(monkeypatch, fake_backend())
    result = runner.invoke(cli.app, ["test", "статус", "--summary"])
    assert result.exit_code == 0, result.output
    assert "Alice would say" in result.output
    assert "device_on" not in result.output


def test_test_honours_the_locale(monkeypatch, fake_backend):
    backend = fake_backend()
    _wire(monkeypatch, backend)
    result = runner.invoke(cli.app, ["test", "turn on the lamp", "--locale", "en-US"])
    assert result.exit_code == 0, result.output
    assert "Turned on" in _json(result)["response"]["text"]


def test_test_can_send_a_button_press(monkeypatch, fake_backend):
    backend = fake_backend()
    _wire(monkeypatch, backend)
    result = runner.invoke(
        cli.app, ["test", "", "--payload", '{"intent": "status"}']
    )
    assert result.exit_code == 0, result.output
    assert ("status",) in backend.calls


def test_test_refuses_an_invalid_payload(monkeypatch, fake_backend):
    _wire(monkeypatch, fake_backend())
    result = runner.invoke(cli.app, ["test", "", "--payload", "not json"])
    assert result.exit_code == 1
    assert "must be JSON" in result.output


def test_test_show_request_writes_the_body(monkeypatch, fake_backend):
    _wire(monkeypatch, fake_backend())
    result = runner.invoke(cli.app, ["test", "статус", "--show-request"])
    assert result.exit_code == 0, result.output
    assert '"SimpleUtterance"' in result.output


# ── model ───────────────────────────────────────────────────────────────────


def test_model_prints_valid_json_to_stdout(monkeypatch, fake_backend):
    backend = fake_backend(inventory=[{"name": "Desk lamp"}])
    _wire(monkeypatch, backend)
    result = runner.invoke(cli.app, ["model"])
    assert result.exit_code == 0, result.output
    document = _json(result)
    assert document["schema"] == "navig-alice/skill-settings/1"
    assert document["devices"] == ["Desk lamp"]


def test_model_writes_a_file_and_summarises(monkeypatch, fake_backend, tmp_path):
    backend = fake_backend(inventory=[{"name": "Desk lamp"}])
    _wire(monkeypatch, backend)
    target = tmp_path / "alice-skill.json"
    result = runner.invoke(cli.app, ["model", "--out", str(target), "--json"])
    assert result.exit_code == 0, result.output
    summary = _json(result)
    assert summary["ok"] is True
    assert summary["devices"] == 1
    assert json.loads(target.read_text(encoding="utf-8"))["devices"] == ["Desk lamp"]


def test_model_reports_a_write_failure(monkeypatch, fake_backend, tmp_path):
    _wire(monkeypatch, fake_backend())
    directory = tmp_path / "model.json"
    directory.mkdir()
    result = runner.invoke(cli.app, ["model", "--out", str(directory)])
    assert result.exit_code == 1
    assert "couldn't write" in result.output


# ── setup ───────────────────────────────────────────────────────────────────


def test_setup_prints_the_console_and_tunnel_steps(monkeypatch):
    monkeypatch.setattr(cli, "_settings", lambda: Settings(port=8791))
    result = runner.invoke(cli.app, ["setup"])
    assert result.exit_code == 0, result.output
    for fragment in ("dialogs.yandex.ru", "cloudflared", "tunnel --url", "serve"):
        assert fragment in result.output


def test_setup_json_lists_every_step(monkeypatch):
    monkeypatch.setattr(cli, "_settings", lambda: Settings())
    result = runner.invoke(cli.app, ["setup", "--json"])
    assert result.exit_code == 0, result.output
    payload = _json(result)
    assert payload["ok"] is True
    assert len(payload["steps"]) >= 8
    assert payload["steps"][0]["step"] == 1
    assert payload["steps"][0]["commands"]


# ── status ──────────────────────────────────────────────────────────────────


def test_status_json_reports_the_wiring(monkeypatch, fake_backend):
    backend = fake_backend(available={"home": True})
    _wire(monkeypatch, backend, Settings(skill_id="skill-uuid", iot_token="y0_AgAAAA-token"))
    monkeypatch.setattr(cli, "_probe", lambda host, port: {"kind": "down"})
    result = runner.invoke(cli.app, ["status", "--json"])
    assert result.exit_code == 0, result.output
    payload = _json(result)
    assert payload["server_running"] is False
    assert payload["skill_id_configured"] is True
    assert payload["iot_token_configured"] is True
    assert payload["backends"]["home"] is True
    assert "y0_AgAAAA-token" not in result.stdout


def test_status_table_mentions_the_next_step(monkeypatch, fake_backend):
    _wire(monkeypatch, fake_backend())
    monkeypatch.setattr(cli, "_probe", lambda host, port: {"kind": "down"})
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0, result.output
    assert "navig alice serve" in result.output


def test_status_detects_a_running_webhook(monkeypatch, fake_backend):
    _wire(monkeypatch, fake_backend())
    monkeypatch.setattr(
        cli, "_probe",
        lambda host, port: {"kind": "ours", "health": {"requests": 3, "verification": True}},
    )
    result = runner.invoke(cli.app, ["status", "--json"])
    payload = _json(result)
    assert payload["server_running"] is True
    assert payload["server"]["requests"] == 3


# ── station ─────────────────────────────────────────────────────────────────


def test_station_without_a_token_explains_how_to_set_one(monkeypatch):
    monkeypatch.setattr(cli, "_settings", lambda: Settings())
    result = runner.invoke(cli.app, ["station", "devices"])
    assert result.exit_code == 1
    assert "YANDEX_IOT_TOKEN" in result.output
    assert "yandex.iot_token" in result.output


def test_station_devices_lists_the_devices(monkeypatch, fake_station):
    # fixture

    fake = fake_station(devices=[STATION_DEVICE], rooms={"r1": "Гостиная"})
    _wire_station(monkeypatch, fake)
    result = runner.invoke(cli.app, ["station", "devices"])
    assert result.exit_code == 0, result.output
    assert "Станция" in result.output
    assert ("devices", True) in fake.calls


def test_station_devices_json_is_machine_readable(monkeypatch, fake_station):
    # fixture

    fake = fake_station(devices=[STATION_DEVICE], rooms={"r1": "Гостиная"})
    _wire_station(monkeypatch, fake)
    result = runner.invoke(cli.app, ["station", "devices", "--json"])
    payload = _json(result)
    assert payload["count"] == 1
    assert payload["devices"][0]["id"] == "station-1"
    assert payload["rooms"] == {"r1": "Гостиная"}


def test_station_status_overview(monkeypatch, fake_station):
    # fixture

    fake = fake_station(devices=[STATION_DEVICE])
    _wire_station(monkeypatch, fake)
    result = runner.invoke(cli.app, ["station", "status"])
    assert result.exit_code == 0, result.output
    assert "smart home" in result.output


def test_station_status_detail_shows_capabilities(monkeypatch, fake_station):
    # fixture

    fake = fake_station(devices=[STATION_DEVICE])
    _wire_station(monkeypatch, fake)
    result = runner.invoke(cli.app, ["station", "status", "Станция"])
    assert result.exit_code == 0, result.output
    assert "on off" in result.output
    assert "quasar" in result.output


def test_station_status_detail_json(monkeypatch, fake_station):
    # fixture

    fake = fake_station(devices=[STATION_DEVICE])
    _wire_station(monkeypatch, fake)
    payload = _json(runner.invoke(cli.app, ["station", "status", "Станция", "--json"]))
    assert payload["device"]["id"] == "station-1"


@pytest.mark.parametrize(("verb", "expected_on"), [("on", True), ("off", False)])
def test_station_switches_a_device(monkeypatch, fake_station, verb, expected_on):
    # fixture

    fake = fake_station(devices=[STATION_DEVICE])
    _wire_station(monkeypatch, fake)
    result = runner.invoke(cli.app, ["station", verb, "Станция", "--json"])
    assert result.exit_code == 0, result.output
    assert ("set_on_off", "station-1", expected_on) in fake.calls
    assert _json(result)["ok"] is True


def test_station_on_failure_exits_nonzero(monkeypatch, fake_station):
    # fixture

    failed = ActionResult(False, status="ERROR", error_message="device is offline")
    fake = fake_station(devices=[STATION_DEVICE], result=failed)
    _wire_station(monkeypatch, fake)
    result = runner.invoke(cli.app, ["station", "on", "Станция"])
    assert result.exit_code == 1
    assert "device is offline" in result.output


def test_station_resolve_error_exits_nonzero(monkeypatch, fake_station):
    # fixture

    fake = fake_station(devices=[STATION_DEVICE],
                             resolve_error=StationError("no device matches 'x'"))
    _wire_station(monkeypatch, fake)
    result = runner.invoke(cli.app, ["station", "on", "x"])
    assert result.exit_code == 1
    assert "no device matches" in result.output


def test_station_speak_reports_the_speaker(monkeypatch, fake_station):
    # fixture

    fake = fake_station(devices=[STATION_DEVICE])
    _wire_station(monkeypatch, fake)
    result = runner.invoke(cli.app, ["station", "speak", "Привет"])
    assert result.exit_code == 0, result.output
    assert "Станция" in result.output
    assert ("speak", "station-1", "Привет") in fake.calls


def test_station_speak_warns_when_the_text_is_clipped(monkeypatch, fake_station):
    # fixture

    fake = fake_station(devices=[STATION_DEVICE])
    _wire_station(monkeypatch, fake)
    result = runner.invoke(cli.app, ["station", "speak", "x" * 150, "--json"])
    assert result.exit_code == 0, result.output
    assert _json(result)["clipped"] is True


def test_station_speak_failure_exits_nonzero(monkeypatch, fake_station):
    # fixture

    failed = ActionResult(False, status="ERROR", error_code="QUASAR_NOT_READY")
    fake = fake_station(devices=[STATION_DEVICE], result=failed)
    _wire_station(monkeypatch, fake)
    result = runner.invoke(cli.app, ["station", "speak", "привет"])
    assert result.exit_code == 1
    assert "QUASAR_NOT_READY" in result.output


def test_station_command_sends_the_text(monkeypatch, fake_station):
    # fixture

    fake = fake_station(devices=[STATION_DEVICE])
    _wire_station(monkeypatch, fake)
    result = runner.invoke(cli.app, ["station", "command", "включи свет", "--json"])
    assert result.exit_code == 0, result.output
    assert ("command", "station-1", "включи свет") in fake.calls


def test_station_speaker_error_exits_nonzero(monkeypatch, fake_station):
    # fixture

    fake = fake_station(devices=[],
                             speaker_error=StationError("no Yandex Station"))
    _wire_station(monkeypatch, fake)
    result = runner.invoke(cli.app, ["station", "speak", "привет"])
    assert result.exit_code == 1
    assert "no Yandex Station" in result.output
