"""The CLI surface: model, test, setup, status, speak — no subprocess, no port."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

import navig_alexa.commands.alexa as cli
from navig_alexa.backend import Outcome
from navig_alexa.config import Settings
from navig_alexa.model import validate_model

runner = CliRunner()


@pytest.fixture
def settings() -> Settings:
    return Settings()


def _wire(monkeypatch, backend, settings: Settings) -> Settings:
    monkeypatch.setattr(cli, "_settings", lambda: settings)
    monkeypatch.setattr(cli, "_backend", lambda _settings: backend)
    return settings


def _json_stdout(result) -> dict:
    return json.loads(result.stdout)


def test_every_promised_command_is_registered():
    names = {command.name for command in cli.app.registered_commands}
    assert {
        "model",
        "test",
        "serve",
        "setup",
        "status",
        "speak",
        "login",
        "devices",
        "announce",
        "routines",
        "routine",
    } <= names


def test_model_writes_a_valid_interaction_model(monkeypatch, fake_backend, tmp_path, settings):
    backend = fake_backend(inventory=[{"name": "Desk Lamp", "room": "Office"}])
    _wire(monkeypatch, backend, settings)
    target = tmp_path / "alexa-model.json"
    result = runner.invoke(cli.app, ["model", "--out", str(target)])
    assert result.exit_code == 0, result.output
    document = json.loads(target.read_text(encoding="utf-8"))
    assert validate_model(document) == []
    language = document["interactionModel"]["languageModel"]
    assert language["invocationName"] == "navig"
    assert "wrote" in result.output
    assert ("inventory",) in backend.calls


def test_model_to_stdout_is_pure_json(monkeypatch, fake_backend, settings):
    _wire(monkeypatch, fake_backend(), settings)
    result = runner.invoke(cli.app, ["model"])
    assert result.exit_code == 0, result.output
    document = _json_stdout(result)
    assert validate_model(document) == []


def test_model_can_override_the_invocation_name(monkeypatch, fake_backend, settings):
    _wire(monkeypatch, fake_backend(), settings)
    result = runner.invoke(cli.app, ["model", "--invocation", "navig home"])
    assert result.exit_code == 0, result.output
    document = _json_stdout(result)
    assert document["interactionModel"]["languageModel"]["invocationName"] == "navig home"


def test_model_reports_a_write_failure(monkeypatch, fake_backend, settings, tmp_path):
    _wire(monkeypatch, fake_backend(), settings)
    # Force a real failure: the output path is an existing directory.
    directory = tmp_path / "model.json"
    directory.mkdir()
    result = runner.invoke(cli.app, ["model", "--out", str(directory)])
    assert result.exit_code == 1
    assert "couldn't write" in result.output


def test_model_json_summary(monkeypatch, fake_backend, settings, tmp_path):
    _wire(monkeypatch, fake_backend(), settings)
    target = tmp_path / "model.json"
    result = runner.invoke(cli.app, ["model", "--out", str(target), "--json"])
    assert result.exit_code == 0, result.output
    summary = _json_stdout(result)
    assert summary["ok"] is True
    assert summary["path"] == str(target)
    assert summary["intents"] >= 8


def test_test_runs_an_utterance_through_the_handler(monkeypatch, fake_backend, settings):
    backend = fake_backend()
    _wire(monkeypatch, backend, settings)
    result = runner.invoke(cli.app, ["test", "turn on the desk lamp"])
    assert result.exit_code == 0, result.output
    response = _json_stdout(result)
    assert "desk lamp" in response["response"]["outputSpeech"]["ssml"]
    assert backend.calls == [("device", "on", "desk lamp")]


def test_test_strips_the_invocation_phrase(monkeypatch, fake_backend, settings):
    backend = fake_backend()
    _wire(monkeypatch, backend, settings)
    result = runner.invoke(cli.app, ["test", "Alexa, ask NAVIG to turn on the desk lamp"])
    assert result.exit_code == 0, result.output
    assert backend.calls == [("device", "on", "desk lamp")]


def test_test_unknown_utterance_prints_a_fallback_response(monkeypatch, fake_backend, settings):
    backend = fake_backend()
    _wire(monkeypatch, backend, settings)
    result = runner.invoke(cli.app, ["test", "make me a sandwich"])
    assert result.exit_code == 0, result.output
    response = _json_stdout(result)
    assert response["response"]["shouldEndSession"] is False
    assert backend.calls == []


def test_test_can_force_an_intent_and_slots(monkeypatch, fake_backend, settings):
    backend = fake_backend()
    _wire(monkeypatch, backend, settings)
    result = runner.invoke(
        cli.app,
        ["test", "anything", "--intent", "DeviceOnIntent", "--slot", "device=attic"],
    )
    assert result.exit_code == 0, result.output
    assert backend.calls == [("device", "on", "attic")]


def test_test_rejects_a_malformed_slot(monkeypatch, fake_backend, settings):
    _wire(monkeypatch, fake_backend(), settings)
    result = runner.invoke(cli.app, ["test", "hello", "--slot", "nonsense"])
    assert result.exit_code == 1
    assert "bad --slot" in result.output


def test_setup_prints_the_console_and_tunnel_steps(monkeypatch, settings):
    _wire(monkeypatch, lambda: None, settings)
    result = runner.invoke(cli.app, ["setup"])
    assert result.exit_code == 0, result.output
    assert "developer.amazon.com" in result.output
    assert "/alexa" in result.output
    assert "alexa.skill_id" in result.output
    assert "cloudflared" in result.output
    assert "Home Assistant" in result.output


def test_setup_json(monkeypatch, settings):
    _wire(monkeypatch, lambda: None, settings)
    result = runner.invoke(cli.app, ["setup", "--json"])
    assert result.exit_code == 0, result.output
    payload = _json_stdout(result)
    assert payload["ok"] is True
    assert len(payload["steps"]) >= 6
    assert payload["steps"][0]["commands"]


def test_serve_refuses_to_disable_verification_on_a_public_interface(monkeypatch, settings):
    _wire(monkeypatch, lambda: None, settings)
    result = runner.invoke(cli.app, ["serve", "--no-verify", "--host", "0.0.0.0"])
    assert result.exit_code == 1
    assert "refusing" in result.output
    assert "loopback" in result.output


def test_serve_no_verify_warns_loudly(monkeypatch, settings):
    _wire(monkeypatch, lambda: None, settings)
    monkeypatch.setattr(cli, "_warm", lambda handler: None)
    started = {}
    monkeypatch.setattr(
        cli,
        "_serve",
        lambda app, host, port, level: started.update(host=host, port=port) or 0,
    )
    result = runner.invoke(cli.app, ["serve", "--no-verify"])
    assert result.exit_code == 0, result.output
    assert "SIGNATURE VERIFICATION IS DISABLED" in result.output
    assert started == {"host": "127.0.0.1", "port": 8787}


def test_serve_starts_with_verification_on(monkeypatch, settings):
    _wire(monkeypatch, lambda: None, settings)
    monkeypatch.setattr(cli, "_warm", lambda handler: None)
    monkeypatch.setattr(cli, "_serve", lambda app, host, port, level: 0)
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 0, result.output
    assert "Skill endpoint" in result.output
    assert "Verification" in result.output


def test_serve_reports_a_bind_failure(monkeypatch, settings):
    _wire(monkeypatch, lambda: None, settings)
    monkeypatch.setattr(cli, "_warm", lambda handler: None)

    def boom(app, host, port, level):
        raise OSError("address already in use")

    monkeypatch.setattr(cli, "_serve", boom)
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 1
    assert "couldn't bind" in result.output
    assert "address already in use" in result.output


def test_status_json(monkeypatch, fake_backend, settings):
    backend = fake_backend(available={"home": True, "lights": True})
    _wire(monkeypatch, backend, settings)
    monkeypatch.setattr(cli, "_probe", lambda host, port, timeout=0.6: {"kind": "down"})
    result = runner.invoke(cli.app, ["status", "--json"])
    assert result.exit_code == 0, result.output
    payload = _json_stdout(result)
    assert payload["skill_id_configured"] is False
    assert payload["server_running"] is False
    assert payload["port_in_use_by"] is None
    assert payload["backends"]["home"] is True
    assert payload["backends"]["tv"] is False
    assert payload["cloudflared"] is None or isinstance(payload["cloudflared"], str)


def test_status_table(monkeypatch, fake_backend, settings):
    backend = fake_backend(available={"home": True})
    _wire(monkeypatch, backend, settings)
    monkeypatch.setattr(
        cli,
        "_probe",
        lambda host, port, timeout=0.6: {
            "kind": "ours",
            "health": {"ok": True, "service": "navig-alexa", "verification": True},
        },
    )
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0, result.output
    for expected in ("Skill id", "Server", "Cloudflared", "navig home", "Next step"):
        assert expected in result.output
    assert "running" in result.output


def test_status_reports_a_foreign_service_on_the_port(monkeypatch, fake_backend, settings):
    backend = fake_backend()
    _wire(monkeypatch, backend, settings)
    monkeypatch.setattr(
        cli,
        "_probe",
        lambda host, port, timeout=0.6: {"kind": "foreign", "service": "schema-edge"},
    )
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0, result.output
    assert "schema-edge" in result.output
    assert "busy" in result.output
    payload = _json_stdout(
        runner.invoke(cli.app, ["status", "--json"])
    )
    assert payload["server_running"] is False
    assert payload["port_in_use_by"] == "schema-edge"


def test_speak_reports_success(monkeypatch, fake_backend, settings):
    backend = fake_backend()
    _wire(monkeypatch, backend, settings)
    result = runner.invoke(cli.app, ["speak", "Dinner is ready", "--room", "Kitchen"])
    assert result.exit_code == 0, result.output
    assert ("speak", "Dinner is ready", "Kitchen") in backend.calls
    assert "Dinner is ready Kitchen ok" in result.output


def test_speak_reports_failure_honestly(monkeypatch, fake_backend, settings):
    backend = fake_backend(
        outcomes={"speak": Outcome(False, "I didn't speak that.", detail="no backend")}
    )
    _wire(monkeypatch, backend, settings)
    result = runner.invoke(cli.app, ["speak", "Dinner is ready"])
    assert result.exit_code == 1
    assert "I didn't speak that." in result.output
    assert "no backend" in result.output


def test_speak_json(monkeypatch, fake_backend, settings):
    backend = fake_backend(
        outcomes={"speak": Outcome(False, "I didn't speak that.", detail="no backend")}
    )
    _wire(monkeypatch, backend, settings)
    result = runner.invoke(cli.app, ["speak", "Dinner is ready", "--json"])
    assert result.exit_code == 1
    payload = _json_stdout(result)
    assert payload["ok"] is False
    assert payload["detail"] == "no backend"
