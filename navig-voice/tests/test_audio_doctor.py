"""The optional audio loop's gates, the loop itself (with fakes), and doctor truthfulness."""

from __future__ import annotations

from navig_voice import __version__
from navig_voice import audio, doctor
from navig_voice.config import VoiceConfig
from navig_voice.home import CommandResult
from navig_voice.tts import TtsManager


class FakeStack:
    """A stand-in for the audio adapters: records what the loop asked it to do."""

    def __init__(self, *, transcripts: list[str] | None = None, fail_wake_after: int | None = None):
        self.transcripts = list(transcripts or ["turn on the desk lamp"])
        self.said: list[str] = []
        self.spoken: list[str] = []
        self.wakes = 0
        self.fail_wake_after = fail_wake_after

    def wait_for_wake(self) -> bool:
        self.wakes += 1
        if self.fail_wake_after is not None and self.wakes > self.fail_wake_after:
            raise KeyboardInterrupt
        return True

    def record(self) -> bytes:
        return b"audio"

    def transcribe(self, audio_bytes: bytes) -> str:
        return self.transcripts.pop(0) if self.transcripts else ""

    def speak(self, text: str) -> bool:
        self.said.append(text)
        return True

    def describe(self) -> dict:
        return {"wake": "fake", "asr": "fake", "tts": [], "tts_spoken": len(self.said)}


def _missing_manager(probe) -> TtsManager:
    return TtsManager(config=VoiceConfig(), probe=probe, runner=lambda *args: CommandResult(True))


# ── capability gates ─────────────────────────────────────────────────────


def test_all_capabilities_missing(fake_probe):
    missing = audio.missing_capabilities(fake_probe())
    assert {capability.key for capability in missing} == {"numpy", "sounddevice", "wake", "asr"}


def test_energy_drops_the_wake_requirement(fake_probe):
    missing = audio.missing_capabilities(fake_probe(), energy=True)
    assert {capability.key for capability in missing} == {"numpy", "sounddevice", "asr"}


def test_install_hint_is_exact(fake_probe):
    hint = audio.install_hint(audio.missing_capabilities(fake_probe()))
    assert 'pip install "navig-voice[audio]"' in hint
    assert "navig assistant doctor" in hint


def test_build_stack_refuses_with_the_install_hint(fake_probe):
    try:
        audio.build_stack(VoiceConfig(), engine=None, tts=None, probe=fake_probe())
    except audio.ListenError as exc:
        assert "audio loop needs" in str(exc)
        assert 'pip install "navig-voice[audio]"' in exc.hint
    else:  # pragma: no cover - the assertion above is the contract
        raise AssertionError("build_stack did not refuse a machine without the extras")


def test_build_stack_selects_openwakeword_and_faster_whisper(fake_probe):
    probe = fake_probe(
        modules=("numpy", "sounddevice", "openwakeword", "faster_whisper"), platform="linux"
    )
    manager = _missing_manager(probe)
    stack = audio.build_stack(VoiceConfig(), engine=None, tts=manager, probe=probe)
    described = stack.describe()
    assert described["wake"] == "openwakeword"
    assert described["asr"] == "faster-whisper"


def test_build_stack_energy_mode(fake_probe):
    probe = fake_probe(modules=("numpy", "sounddevice", "faster_whisper"), platform="linux")
    manager = _missing_manager(probe)
    stack = audio.build_stack(
        VoiceConfig(), engine=None, tts=manager, probe=probe, energy=True
    )
    assert stack.wake_name == "energy"


def test_build_stack_explicit_wake_engine_missing(fake_probe):
    probe = fake_probe(modules=("numpy", "sounddevice", "faster_whisper"), platform="linux")
    manager = _missing_manager(probe)
    try:
        audio.build_stack(
            VoiceConfig(wake_engine="porcupine"), engine=None, tts=manager, probe=probe
        )
    except audio.ListenError as exc:
        assert "porcupine" in str(exc)
        assert "wake" in exc.hint
    else:  # pragma: no cover
        raise AssertionError("an explicit missing wake engine must refuse")


def test_build_stack_vosk_without_a_model_is_explained(fake_probe):
    probe = fake_probe(
        modules=("numpy", "sounddevice", "openwakeword", "vosk"), platform="linux"
    )
    manager = _missing_manager(probe)
    try:
        audio.build_stack(VoiceConfig(), engine=None, tts=manager, probe=probe)
    except audio.ListenError as exc:
        assert "vosk" in str(exc).lower()
        assert "model" in exc.hint.lower()
    else:  # pragma: no cover
        raise AssertionError("vosk without a model must refuse")


# ── the loop ─────────────────────────────────────────────────────────────


def test_listen_loop_runs_one_turn(make_engine, fake_home):
    engine = make_engine(home=fake_home())
    stack = FakeStack(transcripts=["turn on the desk lamp"])
    printed: list[str] = []
    turns = audio.listen_loop(stack, engine, once=True, printer=printed.append)
    assert turns == 1
    assert any("You: turn on the desk lamp" in line for line in printed)
    assert any("Desk lamp" in line for line in printed)
    assert stack.said
    assert "turn on" in stack.said[0].lower() or "Desk lamp" in stack.said[0]


def test_listen_loop_handles_an_empty_transcript(make_engine):
    engine = make_engine()
    stack = FakeStack(transcripts=[""], fail_wake_after=1)
    printed: list[str] = []
    turns = audio.listen_loop(stack, engine, printer=printed.append)
    assert turns == 0
    assert any("didn't catch that" in line for line in printed)


def test_listen_loop_announces_due_timers(make_engine, clock):
    engine = make_engine()
    engine.ask("set a timer for 1 minute")
    clock.advance(61)
    stack = FakeStack(transcripts=["what time is it"])
    printed: list[str] = []
    audio.listen_loop(stack, engine, once=True, printer=printed.append)
    assert any("timer" in line.lower() for line in printed)
    assert any("timer" in spoken.lower() for spoken in stack.said)


# ── doctor ───────────────────────────────────────────────────────────────


def _checked(probe, *, home=None, runner=None):
    return doctor.checks(
        VoiceConfig(),
        probe=probe,
        home=home,
        runner=runner or (lambda argv, timeout, stdin: CommandResult(ok=False, missing=True)),
    )


def test_doctor_reports_missing_pieces_with_hints(fake_probe, fake_home):
    results = _checked(
        fake_probe(platform="linux"), home=fake_home(available=False)
    )
    by_name = {check.name: check for check in results}
    assert by_name["numpy"].ok is False
    assert 'pip install "navig-voice[audio]"' in by_name["numpy"].hint
    assert by_name["wake word (openWakeWord or Porcupine)"].ok is False
    assert by_name["navig home"].ok is False
    assert by_name["navig home"].hint
    summary = doctor.summary(results)
    assert summary["listen_ready"] is False
    assert summary["say_ready"] is False
    assert summary["install"]


def test_doctor_verifies_what_is_installed(fake_probe, fake_home):
    probe = fake_probe(
        modules=("numpy", "sounddevice", "openwakeword", "faster_whisper"),
        commands=("powershell",),
        platform="win32",
    )
    results = _checked(
        probe,
        home=fake_home(),
        runner=lambda argv, timeout, stdin: CommandResult(ok=True),
    )
    by_name = {check.name: check for check in results}
    assert by_name["numpy"].ok is True
    assert by_name["PortAudio capture (sounddevice)"].ok is True
    assert by_name["wake word (openWakeWord or Porcupine)"].ok is True
    assert by_name["speech to text (faster-whisper or vosk)"].ok is True
    assert by_name["windows-sapi"].ok is True
    assert by_name["navig home"].ok is True
    summary = doctor.summary(results)
    assert summary["listen_ready"] is True
    assert summary["say_ready"] is True


def test_doctor_reports_a_corrupt_state_file(fake_probe, fake_home, state_dir):
    from navig_voice import paths

    paths.ensure_dir()
    paths.timers_path().write_text("{broken", encoding="utf-8")
    results = _checked(fake_probe(platform="linux"), home=fake_home(available=False))
    timers = next(check for check in results if check.name == "timers file")
    assert timers.ok is False
    assert "not valid JSON" in timers.detail
    assert timers.hint


def test_doctor_json_payload(fake_probe, fake_home, state_dir):
    payload = doctor.describe(
        VoiceConfig(),
        probe=fake_probe(platform="linux"),
        home=fake_home(available=False),
        runner=lambda argv, timeout, stdin: CommandResult(ok=False, missing=True),
    )
    assert payload["version"] == __version__
    assert isinstance(payload["checks"], list)
    assert payload["summary"]["listen_ready"] is False
    assert payload["paths"]["timers"].endswith("timers.json")
    assert payload["config"]["port"] == 8792


def test_group_labels_cover_every_check(fake_probe, fake_home):
    results = _checked(fake_probe(), home=fake_home(available=False))
    for check in results:
        assert check.group in doctor.GROUPS
        assert doctor.GROUP_LABELS[check.group]
