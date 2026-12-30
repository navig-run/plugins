"""The CLI surface: ask, say, serve, listen, doctor, skills, timers, alarms, profile."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_voice import paths
from navig_voice.commands import voice as cli
from navig_voice.config import VoiceConfig
from navig_voice.skills.base import Reply
from navig_voice.tts import TtsResult

runner = CliRunner()


class StubEngine:
    def __init__(self, reply: Reply | None = None, manifests: list[dict] | None = None) -> None:
        self.reply = reply or Reply(
            speech="hello", display_text="hello", intent="help", skill="help", language="en"
        )
        self.calls: list[dict] = []
        self._manifests = manifests or [
            {
                "name": "home",
                "description": "control the home",
                "acceptedIntents": ["home.power"],
                "dataSources": ["navig home list --json"],
                "handler": "navig_voice.skills.home:HomeSkill",
                "requiresCommit": [],
                "slots": [],
            }
        ]

    def ask(self, text, language=None, *, force_plan=False, confirm_token=""):
        self.calls.append(
            {"text": text, "language": language, "force_plan": force_plan,
             "confirm": confirm_token}
        )
        return self.reply

    def confirm(self, token):
        self.calls.append({"confirm": token})
        return self.reply

    def skills(self):
        return self._manifests


class StubTts:
    def __init__(self, result: TtsResult | None = None) -> None:
        self.result = result or TtsResult(ok=True, engine="windows-sapi", text="hello")
        self.calls: list[tuple[str, dict]] = []

    def say(self, text, **kwargs):
        self.calls.append((text, kwargs))
        return self.result


@pytest.fixture
def settings() -> VoiceConfig:
    return VoiceConfig(language="en")


@pytest.fixture
def wire(monkeypatch, settings):
    def connect(engine: StubEngine | None = None, tts: StubTts | None = None):
        stub_engine = engine or StubEngine()
        stub_tts = tts or StubTts()
        monkeypatch.setattr(cli, "_settings", lambda: settings)
        monkeypatch.setattr(cli, "_engine", lambda _settings: stub_engine)
        monkeypatch.setattr(cli, "_tts", lambda _settings: stub_tts)
        return stub_engine, stub_tts

    return connect


def _json(result) -> dict:
    return json.loads(result.stdout)


# ── ask ──────────────────────────────────────────────────────────────────


def test_ask_prints_the_reply_and_metadata(wire):
    wire()
    result = runner.invoke(cli.app, ["ask", "hello"])
    assert result.exit_code == 0, result.output
    assert "hello" in result.output
    assert "intent help" in result.output
    assert "skill help" in result.output


def test_ask_passes_text_and_language(wire):
    engine, _ = wire()
    runner.invoke(cli.app, ["ask", "turn on the lamp", "--language", "fr"])
    assert engine.calls[-1]["text"] == "turn on the lamp"
    assert engine.calls[-1]["language"] == "fr"


def test_ask_json_shape(wire):
    wire()
    result = runner.invoke(cli.app, ["ask", "hello", "--json"])
    payload = _json(result)
    assert payload["ok"] is True
    assert payload["speech"] == "hello"
    assert payload["display_text"] == "hello"
    assert payload["intent"] == "help"


def test_ask_confirm_passes_the_token(wire):
    engine, _ = wire()
    runner.invoke(cli.app, ["ask", "turn off everything", "--confirm", "plan-abc"])
    assert engine.calls[-1]["confirm"] == "plan-abc"


def test_ask_plan_prints_the_confirmation_command(wire):
    reply = Reply(
        speech="I can turn off 3 devices.",
        display_text="Desk lamp: off",
        intent="home.power",
        skill="home",
        data={
            "requires_confirmation": True,
            "plan": {"token": "plan-abc"},
        },
    )
    wire(StubEngine(reply=reply))
    result = runner.invoke(cli.app, ["ask", "turn off everything"])
    assert result.exit_code == 0, result.output
    assert "--confirm plan-abc" in result.output
    assert "nothing was changed" in result.output


def test_ask_force_plan_flag(wire):
    engine, _ = wire()
    runner.invoke(cli.app, ["ask", "turn on the lamp", "--plan"])
    assert engine.calls[-1]["force_plan"] is True


def test_ask_failure_exits_nonzero(wire):
    reply = Reply(ok=False, speech="I couldn't do that.", intent="home.power", skill="home")
    wire(StubEngine(reply=reply))
    result = runner.invoke(cli.app, ["ask", "turn on the lamp"])
    assert result.exit_code == 1
    assert "couldn't do that" in result.output


def test_ask_rejects_an_unsupported_language(wire):
    wire()
    result = runner.invoke(cli.app, ["ask", "hello", "--language", "de"])
    assert result.exit_code == 1
    assert "unsupported language" in result.output


def test_ask_speak_uses_tts(wire):
    engine = StubEngine()
    _, tts = wire(engine)
    result = runner.invoke(cli.app, ["ask", "hello", "--speak"])
    assert result.exit_code == 0, result.output
    assert tts.calls
    assert tts.calls[0][0] == "hello"


def test_ask_speak_failure_is_reported(wire):
    _, tts = wire(tts=StubTts(TtsResult(ok=False, detail="no engine")))
    result = runner.invoke(cli.app, ["ask", "hello", "--speak"])
    assert result.exit_code == 1
    assert "not spoken" in result.output


# ── say ──────────────────────────────────────────────────────────────────


def test_say_dry_run(wire):
    tts = StubTts(TtsResult(ok=True, engine="windows-sapi", dry_run=True,
                           detail="would speak via windows-sapi"))
    wire(tts=tts)
    result = runner.invoke(cli.app, ["say", "hello", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "would speak via windows-sapi" in result.output


def test_say_success_and_json(wire):
    wire(tts=StubTts(TtsResult(ok=True, engine="windows-sapi", text="hello")))
    plain = runner.invoke(cli.app, ["say", "hello"])
    assert plain.exit_code == 0, plain.output
    assert "spoke via windows-sapi" in plain.output
    structured = runner.invoke(cli.app, ["say", "hello", "--json"])
    payload = _json(structured)
    assert payload["engine"] == "windows-sapi"
    assert payload["ok"] is True


def test_say_failure_exits_nonzero_with_the_hint(wire):
    tts = StubTts(
        TtsResult(ok=False, detail="no speech engine", hint='pip install "navig-voice[tts]"')
    )
    wire(tts=tts)
    result = runner.invoke(cli.app, ["say", "hello"])
    assert result.exit_code == 1
    assert "nothing spoke" in result.output
    assert "navig-voice[tts]" in result.output


# ── serve ────────────────────────────────────────────────────────────────


class StubChatApp:
    def __init__(self, auth_required: bool = False) -> None:
        self.auth_required = auth_required


def test_serve_prints_the_endpoints_and_binds(monkeypatch, wire, settings):
    wire()
    started: dict = {}

    def fake_serve(chat_app, host, port, level):
        started.update(host=host, port=port, auth=chat_app.auth_required)
        return 0

    monkeypatch.setattr(cli, "_build_app", lambda settings, token="": StubChatApp(False))
    monkeypatch.setattr(cli, "_serve", fake_serve)
    result = runner.invoke(cli.app, ["serve", "--port", "9012"])
    assert result.exit_code == 0, result.output
    assert "OpenAI base URL" in result.output
    assert "9012" in result.output
    assert started == {"host": "127.0.0.1", "port": 9012, "auth": False}


def test_serve_reports_a_bind_failure(monkeypatch, wire):
    wire()
    monkeypatch.setattr(cli, "_build_app", lambda settings, token="": StubChatApp())

    def boom(chat_app, host, port, level):
        raise OSError("address already in use")

    monkeypatch.setattr(cli, "_serve", boom)
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 1
    assert "couldn't bind" in result.output
    assert "address already in use" in result.output


def test_serve_banner_shows_token_requirement(monkeypatch, wire):
    wire()
    monkeypatch.setattr(cli, "_build_app", lambda settings, token="": StubChatApp(True))
    monkeypatch.setattr(cli, "_serve", lambda chat_app, host, port, level: 0)
    result = runner.invoke(cli.app, ["serve"])
    assert "bearer token required" in result.output


# ── doctor / skills ──────────────────────────────────────────────────────


def _doctor_payload() -> dict:
    return {
        "ok": True,
        "version": "0.1.0",
        "config": {},
        "paths": paths.describe(),
        "checks": [
            {"name": "numpy", "group": "audio", "ok": True, "detail": "installed", "hint": ""},
            {
                "name": "wake word (openWakeWord or Porcupine)",
                "group": "wake",
                "ok": False,
                "detail": "missing",
                "hint": 'pip install "navig-voice[wake]"',
            },
        ],
        "summary": {
            "listen_ready": False,
            "listen_ready_energy": False,
            "say_ready": True,
            "missing": ["wake"],
            "install": ['pip install "navig-voice[wake]"'],
            "checked": 2,
            "ok": True,
        },
    }


def test_doctor_table(monkeypatch, wire):
    wire()
    monkeypatch.setattr(cli.doctor_mod, "describe", lambda settings: _doctor_payload())
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "Audio capture" in result.output
    assert "Wake word" in result.output
    assert "navig-voice[wake]" in result.output


def test_doctor_json(monkeypatch, wire):
    wire()
    monkeypatch.setattr(cli.doctor_mod, "describe", lambda settings: _doctor_payload())
    result = runner.invoke(cli.app, ["doctor", "--json"])
    payload = _json(result)
    assert payload["summary"]["say_ready"] is True
    assert payload["version"] == "0.1.0"


def test_skills_table(wire):
    wire()
    result = runner.invoke(cli.app, ["skills"])
    assert result.exit_code == 0, result.output
    assert "home" in result.output
    assert "home.power" in result.output


def test_skills_json(wire):
    wire()
    payload = _json(runner.invoke(cli.app, ["skills", "--json"]))
    assert payload["ok"] is True
    assert payload["skills"][0]["name"] == "home"


# ── timers / alarms / profile ────────────────────────────────────────────


def test_timers_set_list_cancel(wire, state_dir):
    wire()
    created = runner.invoke(cli.app, ["timers", "set", "5m", "--label", "tea"])
    assert created.exit_code == 0, created.output
    assert "Timer set for 5 minutes." in created.output
    listed = runner.invoke(cli.app, ["timers", "list"])
    assert "tea" in listed.output
    structured = _json(runner.invoke(cli.app, ["timers", "list", "--json"]))
    assert structured["timers"][0]["label"] == "tea"
    cancelled = runner.invoke(cli.app, ["timers", "cancel", "tea"])
    assert cancelled.exit_code == 0, cancelled.output
    assert "cancelled 1" in cancelled.output


def test_timers_invalid_duration(wire, state_dir):
    wire()
    result = runner.invoke(cli.app, ["timers", "set", "banana"])
    assert result.exit_code == 1
    assert "could not read a duration" in result.output


def test_timers_cancel_nothing_matched(wire, state_dir):
    wire()
    result = runner.invoke(cli.app, ["timers", "cancel", "nope"])
    assert result.exit_code == 1
    assert "no timer matched" in result.output


def test_alarms_set_list_cancel(wire, state_dir):
    wire()
    created = runner.invoke(cli.app, ["alarms", "set", "7:30", "--label", "wake"])
    assert created.exit_code == 0, created.output
    assert "Alarm set for 7:30." in created.output
    listed = runner.invoke(cli.app, ["alarms", "list"])
    assert "wake" in listed.output
    payload = _json(runner.invoke(cli.app, ["alarms", "list", "--json"]))
    assert payload["alarms"][0]["at"] == "07:30"
    cancelled = runner.invoke(cli.app, ["alarms", "cancel", "wake"])
    assert cancelled.exit_code == 0
    assert "cancelled 1" in cancelled.output


def test_alarms_invalid_time(wire, state_dir):
    wire()
    result = runner.invoke(cli.app, ["alarms", "set", "banana"])
    assert result.exit_code == 1
    assert "could not read a time" in result.output


def test_profile_commands(wire, state_dir):
    wire()
    set_result = runner.invoke(cli.app, ["profile", "set-name", "Alex"])
    assert set_result.exit_code == 0, set_result.output
    assert "Alex" in set_result.output
    shown = _json(runner.invoke(cli.app, ["profile", "show", "--json"]))
    assert shown["profile"]["name"] == "Alex"
    cleared = runner.invoke(cli.app, ["profile", "clear", "--yes"])
    assert cleared.exit_code == 0
    assert "cleared" in cleared.output


# ── listen ───────────────────────────────────────────────────────────────


class EmptyProbe:
    def module(self, name):
        return False

    def command(self, name):
        return False

    def path_of(self, name):
        return name

    def platform(self):
        return "win32"

    def env(self, name):
        return False


def test_listen_refuses_with_the_install_hint(monkeypatch, wire):
    wire()
    monkeypatch.setattr(cli, "_probe", lambda: EmptyProbe())

    def must_not_run(*args, **kwargs):  # pragma: no cover - it must not be called
        raise AssertionError("the loop must not start without the audio extras")

    monkeypatch.setattr(cli, "_run_listen", must_not_run)
    result = runner.invoke(cli.app, ["listen", "--once"])
    assert result.exit_code == 1
    assert "navig-voice[audio]" in result.output
    assert "navig assistant doctor" in result.output


def test_listen_starts_with_the_extras(monkeypatch, wire, fake_probe):
    wire()
    probe = fake_probe(
        modules=("numpy", "sounddevice", "openwakeword", "faster_whisper"), platform="linux"
    )
    monkeypatch.setattr(cli, "_probe", lambda: probe)

    class StubStack:
        wake_name = "openwakeword"
        asr_name = "faster-whisper"

        def describe(self):
            return {"wake": "openwakeword", "asr": "faster-whisper", "tts": [], "tts_spoken": 0}

    monkeypatch.setattr(cli.audio, "build_stack", lambda *args, **kwargs: StubStack())
    monkeypatch.setattr(cli, "_run_listen", lambda *args, **kwargs: 0)
    result = runner.invoke(cli.app, ["listen", "--once"])
    assert result.exit_code == 0, result.output
    assert "Wake word" in result.output
    assert "Speech to text" in result.output


def test_help_lists_the_main_verbs():
    result = runner.invoke(cli.app, ["--help"])
    assert result.exit_code == 0
    for verb in ("ask", "say", "serve", "listen", "doctor", "skills"):
        assert verb in result.output
