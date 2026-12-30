"""The two ways a speaker is real today: this computer's own audio, and a simulation.

Both sit behind the same runtime, engine, policy and journal, so a simulated turn proves
everything except the hardware — and is labelled as simulated wherever it is shown.
"""

from __future__ import annotations

import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable

from navig_voice import endpoints, player as player_mod
from navig_voice.audio import SAMPLE_RATE, FasterWhisperTranscriber, ListenError
from navig_voice.config import VoiceConfig
from navig_voice.devices import DeviceError, DeviceProfile
from navig_voice.ring import Frame, Ring

NO_SPEECH_SECONDS = 6.0


class HostMicrophone:
    """The chosen microphone. The handle is open only while someone is being heard."""

    def __init__(self, profile: DeviceProfile, config: VoiceConfig) -> None:
        self.profile = profile
        self.config = config

    def hardware_muted(self) -> bool | None:
        return None  # a computer's microphone switch is not visible to software

    def capture(self, cancel: threading.Event, on_level: Callable[[float], None]) -> Any:
        import numpy as np  # noqa: PLC0415 - optional extra

        config, block = self.config, int(SAMPLE_RATE * 0.05)
        frames: list[Any] = []
        speaking, quiet, started_at = False, 0.0, time.monotonic()
        with _input_stream(self.profile, block) as stream:
            while not cancel.is_set():
                chunk, _overflow = stream.read(block)
                data = np.asarray(chunk).reshape(-1).copy()
                level = float(np.sqrt(np.mean(np.square(data))))
                on_level(min(1.0, level * 12))
                frames.append(data)
                if level >= config.listen_threshold:
                    speaking, quiet = True, 0.0
                elif speaking:
                    quiet += 0.05
                    if quiet >= config.listen_silence_seconds:
                        break
                elif time.monotonic() - started_at > NO_SPEECH_SECONDS:
                    return None
                else:
                    del frames[:-10]  # keep half a second, so the first word is whole
                if speaking and len(frames) * 0.05 >= config.listen_max_seconds:
                    break
        return None if cancel.is_set() or not speaking else np.concatenate(frames)


def _input_stream(profile: DeviceProfile, block: int) -> Any:
    index = endpoints.index_of(profile.input_id, endpoints.INPUT)
    import sounddevice as sd  # noqa: PLC0415

    try:
        return sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=block, device=index)
    except sd.PortAudioError as exc:
        raise DeviceError("the microphone could not be opened", code="mic_unavailable",
                          hint="close the app that uses it, and allow desktop apps to use the microphone "
                               "in the system privacy settings") from exc


class HostVoice:
    """Speak through the chosen speaker, at or below the owner's volume limit."""

    def __init__(self, profile: DeviceProfile, tts: Any) -> None:
        self.profile = profile
        self.tts = tts

    def speak(self, text: str, language: str, cancel: threading.Event,
              on_level: Callable[[float], None]) -> None:
        with tempfile.TemporaryDirectory(prefix="navig-voice-") as folder:
            target = Path(folder) / "reply.wav"
            rendered = self.tts.render(text, target, language=language)
            if not rendered.ok:
                raise DeviceError(f"no voice could speak: {rendered.detail}", code="tts_unavailable",
                                  hint=rendered.hint)
            if cancel.is_set():
                return
            index = endpoints.index_of(self.profile.output_id, endpoints.OUTPUT)
            try:
                player_mod.play_wav(target, device=index, gain=self.profile.volume_limit, cancel=cancel,
                                    on_level=on_level)
            except Exception as exc:  # noqa: BLE001 - PortAudio's own error type is optional
                raise DeviceError("the speaker could not play", code="output_failed",
                                  hint="check that it is connected and not in use") from exc


class SimulatedMicrophone:
    """Plays WAV files into the pipeline, or hands typed sentences straight through.

    One source per turn; after the last one the room is silent.
    """

    def __init__(self, sources: list[Path | str]) -> None:
        self.sources = list(sources)
        self.switch: bool | None = False

    def hardware_muted(self) -> bool | None:
        return self.switch

    def capture(self, cancel: threading.Event, on_level: Callable[[float], None]) -> Any:
        if self.switch or cancel.is_set() or not self.sources:
            return None
        source = self.sources.pop(0)
        return load_wav(source) if isinstance(source, Path) else source


class TypedText:
    """Stands in for speech recognition when the simulation is given text, and says so."""

    language = ""

    def transcribe(self, audio: Any) -> str:
        return str(audio)


class SimulatedVoice:
    """Keeps what would have been said."""

    def __init__(self) -> None:
        self.spoken: list[tuple[str, str]] = []

    def speak(self, text: str, language: str, cancel: threading.Event,
              on_level: Callable[[float], None]) -> None:
        if not cancel.is_set():
            self.spoken.append((language, text))


class PreviewRing:
    """Remembers the frame a physical ring would show."""

    def __init__(self) -> None:
        self.pixels: Frame = []

    def show(self, pixels: Frame) -> None:
        self.pixels = pixels

    def restore(self) -> None:
        self.pixels = []


def load_wav(path: Path) -> Any:
    """A WAV file as 16 kHz mono float32, which is what the recogniser wants."""
    import numpy as np  # noqa: PLC0415

    with wave.open(str(path), "rb") as source:
        if source.getsampwidth() != 2:
            raise DeviceError("the recording must be a 16-bit WAV file", code="bad_fixture")
        rate, channels = source.getframerate(), source.getnchannels()
        data = np.frombuffer(source.readframes(source.getnframes()), dtype="<i2").astype("float32") / 32768.0
    data = data.reshape(-1, channels).mean(axis=1)
    if rate != SAMPLE_RATE:
        data = np.interp(np.arange(0, len(data), rate / SAMPLE_RATE), np.arange(len(data)), data)
    return data.astype("float32")


class WakeWord:
    """openWakeWord on the chosen microphone; audio never leaves this process."""

    def __init__(self, profile: DeviceProfile, config: VoiceConfig) -> None:
        self.profile = profile
        self.config = config

    def __call__(self, cancel: threading.Event) -> bool:
        import numpy as np  # noqa: PLC0415
        from openwakeword.model import Model  # noqa: PLC0415 - optional extra

        model = Model(wakeword_models=[self.config.wake_model])
        with _input_stream(self.profile, 1280) as stream:
            while not cancel.is_set():
                chunk, _overflow = stream.read(1280)
                scores = model.predict((np.asarray(chunk).reshape(-1) * 32767).astype("int16"))
                if any(float(s) >= self.config.wake_threshold for s in scores.values()):
                    return True
        return False


def wake_support(config: VoiceConfig, probe: Any) -> tuple[bool, str]:
    """Can a wake word work here, and what would have to be said?"""
    if not probe.module("openwakeword"):
        return False, 'the wake-word engine is not installed: pip install "navig-voice[wake]"'
    model = Path(config.wake_model)
    if model.suffix in (".onnx", ".tflite"):
        return (True, f"your model {model.stem}") if model.is_file() else (False, "the wake-word model file is missing")
    return True, f"the built-in phrase '{config.wake_model.replace('_', ' ')}' — no 'Hey Navig' model exists yet"


def build_runtime(profile: DeviceProfile, config: VoiceConfig, *, engine: Any, tts: Any,
                  sources: list[Path | str] | None = None, transcriber: Any = None,
                  on_event: Callable[[dict[str, Any]], None] | None = None) -> Any:
    """The runtime for a profile. Raises :class:`DeviceError` when it may not or cannot run."""
    from navig_voice.probes import Probe  # noqa: PLC0415
    from navig_voice.runtime import SpeakerRuntime  # noqa: PLC0415

    blocked = profile.blocked()
    if blocked is not None:
        raise blocked
    if profile.mode == "native":
        raise DeviceError("the Capsula cannot run the assistant itself", code="native_unavailable",
                          hint="its stock software offers no supported access; use companion mode")
    if profile.language != "auto":
        config = config.with_overrides(language=profile.language)
    engine.device = profile
    engine.router = None  # the core router decides by the owner's rights, not the speaker's
    ring = Ring(PreviewRing())
    if profile.mode == "simulated":
        if not sources:
            raise DeviceError("a simulated speaker needs a recording or a sentence", code="no_fixture",
                              hint='navig assistant simulate --text "what time is it"')
        heard = transcriber or (TypedText() if isinstance(sources[0], str)
                                else FasterWhisperTranscriber(config, download=False))
        return SpeakerRuntime(profile, engine=engine, microphone=SimulatedMicrophone(sources),
                              transcriber=heard, voice=SimulatedVoice(), ring=ring, on_event=on_event)

    def check_audio() -> None:
        endpoints.refresh()
        endpoints.index_of(profile.input_id, endpoints.INPUT)
        endpoints.index_of(profile.output_id, endpoints.OUTPUT)

    check_audio()
    probe = Probe()
    if not probe.module("faster_whisper"):
        raise DeviceError("speech recognition is not installed", code="asr_missing",
                          hint='navig store install "pip:navig-voice[capsula]"')
    wake = None
    if profile.wake == "wake-word":
        ready, detail = wake_support(config, probe)
        if not ready:
            raise DeviceError(detail, code="wake_unavailable", hint="use push-to-talk, or install a model")
        wake = WakeWord(profile, config)
    player = player_mod.MediaPlayer(
        device=lambda: endpoints.index_of(profile.output_id, endpoints.OUTPUT),
        volume_limit=profile.volume_limit, library=config.library, ffmpeg=probe.path_of("ffmpeg"))
    engine.player = player

    def refresh_audio() -> None:
        if not player.title:  # PortAudio must not restart under a playing stream
            check_audio()

    return SpeakerRuntime(profile, engine=engine, microphone=HostMicrophone(profile, config),
                          transcriber=transcriber or FasterWhisperTranscriber(config, download=False),
                          voice=HostVoice(profile, tts), ring=ring, player=player, on_event=on_event,
                          wake=wake, refresh_audio=refresh_audio)


__all__ = ["HostMicrophone", "HostVoice", "ListenError", "PreviewRing", "SimulatedMicrophone",
           "SimulatedVoice", "TypedText", "WakeWord", "build_runtime", "load_wav", "wake_support"]
