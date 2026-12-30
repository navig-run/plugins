"""TTS engine selection, honest reporting and delegation — no audio is played."""

from __future__ import annotations

from navig_voice.config import VoiceConfig
from navig_voice.home import CommandResult
from navig_voice.tts import INSTALL_HINT, TtsManager


class ScriptedRunner:
    """Records argv/stdin and returns scripted results; never spawns anything."""

    def __init__(self, results: list[CommandResult] | None = None) -> None:
        self.calls: list[tuple[list[str], str | None]] = []
        self.results = list(results or [])

    def __call__(self, argv: list[str], timeout: float, stdin: str | None) -> CommandResult:
        self.calls.append((list(argv), stdin))
        if self.results:
            return self.results.pop(0)
        return CommandResult(ok=True)

    def joined(self) -> str:
        return "\n".join(" ".join(call[0]) for call in self.calls)


def test_sapi_is_used_first_on_windows(fake_probe):
    probe = fake_probe(commands=("powershell",), platform="win32")
    runner = ScriptedRunner()
    manager = TtsManager(config=VoiceConfig(), probe=probe, runner=runner)
    result = manager.say("hello")
    assert result.ok is True
    assert result.engine == "windows-sapi"
    assert runner.calls
    assert "-EncodedCommand" in runner.calls[0][0]


def test_dry_run_chooses_without_executing(fake_probe):
    probe = fake_probe(commands=("powershell",), platform="win32")
    runner = ScriptedRunner()
    manager = TtsManager(config=VoiceConfig(), probe=probe, runner=runner)
    result = manager.say("hello", dry_run=True)
    assert result.ok is True
    assert result.dry_run is True
    assert result.engine == "windows-sapi"
    assert runner.calls == []


def test_explicit_unavailable_engine_reports_the_install_hint(fake_probe):
    probe = fake_probe(platform="win32")
    manager = TtsManager(config=VoiceConfig(), probe=probe, runner=ScriptedRunner())
    result = manager.say("hello", engine="windows-sapi")
    assert result.ok is False
    assert result.engine == "windows-sapi"
    assert result.hint
    assert "Windows" in result.hint


def test_unknown_engine_is_refused(fake_probe):
    manager = TtsManager(config=VoiceConfig(), probe=fake_probe(), runner=ScriptedRunner())
    result = manager.say("hello", engine="telepathy")
    assert result.ok is False
    assert "unknown engine" in result.detail
    assert "engines:" in result.hint


def test_no_engine_at_all_is_honest(fake_probe):
    runner = ScriptedRunner([CommandResult(ok=False, missing=True)])
    manager = TtsManager(config=VoiceConfig(), probe=fake_probe(platform="linux"),
                         runner=runner)
    result = manager.say("hello")
    assert result.ok is False
    assert "no speech engine" in result.detail
    assert result.hint == INSTALL_HINT


def test_empty_text_is_refused(fake_probe):
    manager = TtsManager(config=VoiceConfig(), probe=fake_probe(), runner=ScriptedRunner())
    result = manager.say("   ")
    assert result.ok is False
    assert "nothing to say" in result.detail


def test_edge_tts_synthesises_and_plays(fake_probe):
    probe = fake_probe(modules=("edge_tts",), commands=("ffplay",), platform="win32")
    runner = ScriptedRunner([CommandResult(ok=True), CommandResult(ok=True)])
    manager = TtsManager(config=VoiceConfig(), probe=probe, runner=runner)
    result = manager.say("hello", engine="edge-tts")
    assert result.ok is True
    assert result.engine == "edge-tts"
    assert "-m" in runner.calls[0][0]
    assert "edge_tts" in runner.calls[0][0]
    assert "ffplay" in runner.calls[1][0][0]


def test_edge_tts_without_a_player_is_unavailable(fake_probe):
    probe = fake_probe(modules=("edge_tts",), platform="win32")
    manager = TtsManager(config=VoiceConfig(), probe=probe, runner=ScriptedRunner())
    result = manager.say("hello", engine="edge-tts")
    assert result.ok is False
    assert "to play it" in result.detail
    assert "ffmpeg" in result.hint


def test_piper_without_a_model_explains_the_config(fake_probe):
    probe = fake_probe(commands=("piper",), platform="linux")
    manager = TtsManager(config=VoiceConfig(), probe=probe, runner=ScriptedRunner())
    result = manager.say("hello", engine="piper")
    assert result.ok is False
    assert "piper_model" in result.detail


def test_delegates_to_navig_home(fake_probe, fake_home):
    home = fake_home()
    probe = fake_probe(platform="linux")
    manager = TtsManager(config=VoiceConfig(), probe=probe, runner=ScriptedRunner(), home=home)
    result = manager.say("dinner is ready")
    assert result.ok is True
    assert result.engine == "navig-home"
    assert ("speak", {"text": "dinner is ready", "room": ""}) in home.calls


def test_navig_home_without_a_delivered_channel_is_not_success(fake_probe, fake_home):
    home = fake_home(speak_delivered=())
    runner = ScriptedRunner([CommandResult(ok=False, missing=True)])
    manager = TtsManager(config=VoiceConfig(), probe=fake_probe(platform="linux"),
                         runner=runner, home=home)
    result = manager.say("hello")
    assert result.ok is False
    assert "no delivered channel" in result.detail
    assert "Home Assistant" in result.hint


def test_delegates_to_navig_alexa(fake_probe):
    probe = fake_probe(platform="linux")

    class AlexaRunner(ScriptedRunner):
        def __call__(self, argv, timeout, stdin):
            self.calls.append((list(argv), stdin))
            if argv[1:3] == ["alexa", "--help"]:
                return CommandResult(ok=True)
            if argv[1:3] == ["alexa", "speak"]:
                return CommandResult(ok=True, stdout='{"ok": true}')
            return CommandResult(ok=True)

    runner = AlexaRunner()
    manager = TtsManager(config=VoiceConfig(), probe=probe, runner=runner)
    result = manager.say("hello")
    assert result.ok is True
    assert result.engine == "navig-alexa"


def test_available_filters_by_platform(fake_probe):
    probe = fake_probe(commands=("powershell",), platform="win32")
    manager = TtsManager(config=VoiceConfig(), probe=probe, runner=ScriptedRunner())
    names = manager.available()
    assert "windows-sapi" in names
    assert "macos-say" not in names


def test_describe_marks_platform_engines_not_applicable(fake_probe):
    probe = fake_probe(commands=("powershell",), platform="win32")
    manager = TtsManager(config=VoiceConfig(), probe=probe, runner=ScriptedRunner())
    described = {row["name"]: row for row in manager.describe()}
    assert described["windows-sapi"]["available"] is True
    assert described["macos-say"]["available"] is False
    assert described["macos-say"]["hint"] == ""
    assert "win32" in described["macos-say"]["detail"]


def test_engine_hint_for_an_unknown_engine(fake_probe):
    manager = TtsManager(config=VoiceConfig(), probe=fake_probe(), runner=ScriptedRunner())
    assert manager.engine_hint("telepathy") == INSTALL_HINT
