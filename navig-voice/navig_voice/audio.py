"""The optional audio loop: wake word → record → transcribe → ask → speak.

Everything heavy is imported lazily, inside the adapter that needs it. If a piece
is missing, :func:`missing_capabilities` names it and :func:`install_hint` gives
the exact install command; ``navig assistant listen`` refuses to start and prints the
hint instead of pretending the loop works.

The loop is half-duplex: it stops capturing while TTS speaks, so there is no
barge-in yet. That is a deliberate, documented limitation — a real barge-in needs
a duplex WebSocket stream protocol (odd/even stream ids + ``streamcontrol``),
which this plugin does not invent (see the README's "Deferred" section).
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from navig_voice import i18n
from navig_voice.config import VoiceConfig
from navig_voice.probes import Probe
from navig_voice.tts import TtsManager

_log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
READ_BLOCK = 1280  # 80 ms at 16 kHz, openWakeWord's expected frame
WAKE_THRESHOLD = 0.5
#: Names the recogniser would otherwise spell by ear. A sentence, not a list: after a bare
#: list Whisper writes lists too, and "ouvre OBS" came back as "OVRO, B.S.".
VOCABULARY = "Navig works with Schema, OBS and Neuron."
_HINTED = frozenset(VOCABULARY.casefold().replace(",", " ").replace(".", " ").split())


class ListenError(RuntimeError):
    """The audio loop cannot start; ``hint`` is the exact fix."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


@dataclass(frozen=True)
class Capability:
    """One requirement of the real audio loop, and the exact install hint."""

    key: str
    label: str
    group: str
    modules: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    hint: str = ""
    required: bool = True

    def satisfied(self, probe: Probe) -> bool:
        if any(probe.module(name) for name in self.modules):
            return True
        return any(probe.command(name) for name in self.commands)

    def describe(self, probe: Probe, *, energy: bool = False) -> dict[str, Any]:
        ok = self.satisfied(probe)
        detail = "installed" if ok else "missing"
        hint = "" if ok else self.hint
        if self.key == "wake" and energy:
            ok, detail, hint = True, "energy threshold (--energy, no wake word)", ""
        return {
            "name": self.label,
            "group": self.group,
            "ok": ok,
            "detail": detail,
            "hint": hint,
        }


CAPABILITIES: tuple[Capability, ...] = (
    Capability(
        key="numpy",
        label="numpy",
        group="audio",
        modules=("numpy",),
        hint='pip install "navig-voice[audio]"',
    ),
    Capability(
        key="sounddevice",
        label="PortAudio capture (sounddevice)",
        group="audio",
        modules=("sounddevice",),
        hint='pip install "navig-voice[audio]"',
    ),
    Capability(
        key="wake",
        label="wake word (openWakeWord or Porcupine)",
        group="wake",
        modules=("openwakeword", "pvporcupine"),
        hint=(
            'pip install "navig-voice[wake]" (openWakeWord) or "navig-voice[porcupine]" '
            "(needs a Picovoice access key)"
        ),
    ),
    Capability(
        key="asr",
        label="speech to text (faster-whisper or vosk)",
        group="asr",
        modules=("faster_whisper", "vosk"),
        hint='pip install "navig-voice[asr]" (faster-whisper) or "navig-voice[vosk]"',
    ),
)


def missing_capabilities(probe: Probe, *, energy: bool = False) -> list[Capability]:
    """What the loop still needs. ``energy=True`` drops the wake-word requirement."""
    missing = [capability for capability in CAPABILITIES if not capability.satisfied(probe)]
    if energy:
        missing = [capability for capability in missing if capability.key != "wake"]
    return missing


def install_hint(missing: list[Capability]) -> str:
    """The one command that installs the missing pieces (plus a per-piece note)."""
    if not missing:
        return ""
    keys = {capability.key for capability in missing}
    lines = ['pip install "navig-voice[audio]"']
    if "wake" in keys:
        lines.append('  or pip install "navig-voice[porcupine]" + a PICOVOICE_ACCESS_KEY')
    if "asr" in keys:
        lines.append('  or pip install "navig-voice[vosk]" + a downloaded vosk model')
    lines.append("then run: navig assistant doctor")
    return "\n".join(lines)


# ── adapters ─────────────────────────────────────────────────────────────


class SoundDeviceRecorder:
    """Capture one utterance, ending on silence or the configured maximum."""

    def __init__(self, config: VoiceConfig) -> None:
        self.config = config

    def capture(self) -> Any:
        import numpy as np  # noqa: PLC0415 - optional extra
        import sounddevice as sd  # noqa: PLC0415 - optional extra

        rate = SAMPLE_RATE
        block = int(rate * 0.03)
        threshold = float(self.config.listen_threshold)
        max_seconds = float(self.config.listen_max_seconds)
        silence_seconds = float(self.config.listen_silence_seconds)
        frames: list[Any] = []
        started = False
        silent_for = 0.0
        deadline = time.monotonic() + max_seconds + 5.0
        try:
            with sd.InputStream(
                samplerate=rate, channels=1, dtype="float32", blocksize=block
            ) as stream:
                while time.monotonic() < deadline:
                    chunk, _overflow = stream.read(block)
                    data = np.asarray(chunk).reshape(-1)
                    if not data.size:
                        continue
                    frames.append(data)
                    rms = float(np.sqrt(np.mean(np.square(data))))
                    if not started and rms >= threshold:
                        started = True
                    if started:
                        silent_for = silent_for + (block / rate) if rms < threshold else 0.0
                        if silent_for >= silence_seconds:
                            break
                    recorded = len(frames) * block / rate
                    if started and recorded >= max_seconds:
                        break
        except Exception as exc:  # noqa: BLE001 - PortAudio errors must be actionable
            raise ListenError(
                f"could not record from the microphone: {exc}",
                "check that a microphone is connected and the OS lets this app use it",
            ) from exc
        if not frames:
            return np.zeros(0, dtype="float32")
        return np.concatenate(frames)


class OpenWakeWordDetector:
    """openWakeWord, fully local (the model is downloaded on first use)."""

    def __init__(self, config: VoiceConfig) -> None:
        self.config = config

    def wait(self) -> bool:
        import numpy as np  # noqa: PLC0415
        import sounddevice as sd  # noqa: PLC0415
        from openwakeword.model import Model  # noqa: PLC0415

        try:
            model = Model(wakeword_models=[self.config.wake_model])
        except Exception as exc:  # noqa: BLE001
            raise ListenError(
                f"could not load the openWakeWord model {self.config.wake_model!r}: {exc}",
                "set plugins.voice.wake.model to a bundled model (hey_jarvis, alexa, hey_mycroft)",
            ) from exc
        with sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=READ_BLOCK
        ) as stream:
            while True:
                block, _overflow = stream.read(READ_BLOCK)
                scores = model.predict(np.asarray(block).reshape(-1))
                if any(float(score) >= WAKE_THRESHOLD for score in scores.values()):
                    model.reset()
                    return True


class PorcupineDetector:
    """Picovoice Porcupine (needs PICOVOICE_ACCESS_KEY)."""

    def __init__(self, config: VoiceConfig) -> None:
        self.config = config

    def wait(self) -> bool:
        import os  # noqa: PLC0415

        import numpy as np  # noqa: PLC0415
        import pvporcupine  # noqa: PLC0415
        import sounddevice as sd  # noqa: PLC0415

        access_key = os.environ.get("PICOVOICE_ACCESS_KEY", "").strip()
        if not access_key:
            raise ListenError(
                "Porcupine needs an access key",
                "set PICOVOICE_ACCESS_KEY (free at console.picovoice.ai)",
            )
        keyword = "jarvis" if self.config.wake_model in ("", "hey_jarvis") else self.config.wake_model
        detector = pvporcupine.create(access_key=access_key, keywords=[keyword])
        try:
            with sd.InputStream(
                samplerate=detector.sample_rate,
                channels=1,
                dtype="int16",
                blocksize=detector.frame_length,
            ) as stream:
                while True:
                    block, _overflow = stream.read(detector.frame_length)
                    if detector.process(np.asarray(block).reshape(-1)) >= 0:
                        return True
        finally:
            detector.delete()


class EnergyDetector:
    """No wake word: any speech above the RMS threshold starts a turn (``--energy``)."""

    def __init__(self, config: VoiceConfig) -> None:
        self.config = config

    def wait(self) -> bool:
        import numpy as np  # noqa: PLC0415
        import sounddevice as sd  # noqa: PLC0415

        with sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=READ_BLOCK
        ) as stream:
            while True:
                block, _overflow = stream.read(READ_BLOCK)
                data = np.asarray(block).reshape(-1)
                if not data.size:
                    continue
                if float(np.sqrt(np.mean(np.square(data)))) >= self.config.listen_threshold:
                    return True


_PLAIN_MODELS = frozenset({"tiny", "tiny.en", "base", "base.en", "small", "small.en", "medium", "medium.en",
                           "large-v1", "large-v2", "large-v3"})


def model_present(name: str) -> bool:
    """Is this Whisper model already on disk? Never touches the network."""
    if os.path.isdir(name):
        return True
    if name in _PLAIN_MODELS:
        # Looked up as a file: importing the library costs the gateway memory for good.
        try:
            from huggingface_hub.constants import HF_HUB_CACHE  # noqa: PLC0415 - comes with the extra
        except ImportError:
            return False
        return any(Path(HF_HUB_CACHE).glob(f"models--Systran--faster-whisper-{name}/snapshots/*/model.bin"))
    try:
        from faster_whisper.utils import download_model  # noqa: PLC0415 - optional extra

        download_model(name, local_files_only=True)
    except Exception:  # noqa: BLE001 - not installed, unknown name or not downloaded: all "no"
        return False
    return True


def echoes_hint(text: str) -> bool:
    """Is this the vocabulary hint coming back, instead of speech?

    Whisper does that for noise, sometimes with one word changed: a live headset turn
    without speech came back as "Navig writes Schema, OBS and Neuron."
    """
    words = text.casefold().replace(",", " ").replace(".", " ").split()
    hinted = [word for word in words if word in _HINTED]
    return len(hinted) == len(words) or (len(set(hinted)) >= 5 and len(words) - len(hinted) <= 1)


class FasterWhisperTranscriber:
    """faster-whisper, local (model downloaded once by the library)."""

    def __init__(self, config: VoiceConfig, *, download: bool = True) -> None:
        self.config = config
        #: A configured speaker never downloads a model on its own; setup asks first.
        self.download = download
        self._model: Any = None
        #: The language of the last utterance.
        self.language = ""

    def load(self) -> Any:
        """The model, loaded once."""
        from faster_whisper import WhisperModel  # noqa: PLC0415

        if self._model is None:
            try:
                self._model = WhisperModel(
                    self.config.asr_model, device="cpu", compute_type="int8",
                    local_files_only=not self.download,
                )
            except Exception as exc:  # noqa: BLE001
                if not self.download and not model_present(self.config.asr_model):
                    raise ListenError(
                        f"the speech model {self.config.asr_model!r} is not on this computer",
                        "navig assistant setup --download-model",
                    ) from exc
                raise ListenError(
                    f"could not load the faster-whisper model {self.config.asr_model!r}: {exc}",
                    "set plugins.voice.asr.model to a Whisper size (tiny, base, small)",
                ) from exc
        return self._model

    def transcribe(self, audio: Any) -> str:
        model = self.load()
        chosen = self.config.language if self.config.language in i18n.LANGUAGES else None

        def hear(language: str | None) -> Any:
            return model.transcribe(audio, language=language, beam_size=self.config.asr_beam,
                                    condition_on_previous_text=False, initial_prompt=VOCABULARY)

        segments, info = hear(chosen)
        language = chosen or info.language
        if language not in i18n.LANGUAGES:
            # Short sentences are often taken for a neighbouring language (Ukrainian,
            # Spanish), so the choice is limited to the ones the assistant speaks.
            odds = dict(info.all_language_probs or ())
            language = max(i18n.LANGUAGES, key=lambda code: odds.get(code, 0.0))
            segments, _info = hear(language)
        self.language = language
        # Whisper invents a sentence for silence; it also reports that it heard none.
        text = " ".join(s.text.strip() for s in segments
                        if not (s.no_speech_prob > 0.6 and s.avg_logprob < -0.8)).strip()
        return "" if echoes_hint(text) else text


class VoskTranscriber:
    """Vosk, local, needs a downloaded model directory (plugins.voice.asr.vosk_model)."""

    def __init__(self, config: VoiceConfig) -> None:
        self.config = config
        if not config.vosk_model:
            raise ListenError(
                "vosk needs a model directory",
                "download one from alphacephei.com/vosk/models and set plugins.voice.asr.vosk_model",
            )
        import vosk  # noqa: PLC0415

        self._model = vosk.Model(config.vosk_model)

    def transcribe(self, audio: Any) -> str:
        import json  # noqa: PLC0415

        import numpy as np  # noqa: PLC0415
        import vosk  # noqa: PLC0415

        pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("int16").tobytes()
        recognizer = vosk.KaldiRecognizer(self._model, SAMPLE_RATE)
        recognizer.AcceptWaveform(pcm)
        return str(json.loads(recognizer.FinalResult()).get("text") or "").strip()


class TtsSpeaker:
    """Speak through the TTS manager and remember why it could not."""

    def __init__(self, tts: TtsManager) -> None:
        self.tts = tts
        self.problem = ""
        self.spoken = 0

    def speak(self, text: str) -> bool:
        result = self.tts.say(text)
        if result.ok:
            self.spoken += 1
            return True
        self.problem = result.detail or "no speech engine"
        return False


# ── the stack ────────────────────────────────────────────────────────────


class ListenStack:
    """The chosen adapters, one method per stage."""

    def __init__(
        self,
        *,
        config: VoiceConfig,
        wake_name: str,
        asr_name: str,
        detector: Any,
        recorder: Any,
        transcriber: Any,
        speaker: TtsSpeaker,
    ) -> None:
        self.config = config
        self.wake_name = wake_name
        self.asr_name = asr_name
        self.detector = detector
        self.recorder = recorder
        self.transcriber = transcriber
        self.speaker = speaker

    def wait_for_wake(self) -> bool:
        return bool(self.detector.wait())

    def record(self) -> Any:
        return self.recorder.capture()

    def transcribe(self, audio: Any) -> str:
        return str(self.transcriber.transcribe(audio) or "")

    def speak(self, text: str) -> bool:
        return self.speaker.speak(text)

    def describe(self) -> dict[str, Any]:
        return {
            "wake": self.wake_name,
            "asr": self.asr_name,
            "tts": self.speaker.tts.available(),
            "tts_spoken": self.speaker.spoken,
        }


def _wake_choice(probe: Probe, config: VoiceConfig, *, energy: bool) -> str:
    if energy:
        return "energy"
    wanted = (config.wake_engine or "auto").strip().lower()
    if wanted not in ("", "auto"):
        if wanted in ("openwakeword", "open_wake_word") and probe.module("openwakeword"):
            return "openwakeword"
        if wanted == "porcupine" and probe.module("pvporcupine"):
            return "porcupine"
        if wanted == "energy":
            return "energy"
        raise ListenError(
            f"wake engine {wanted!r} is not installed",
            'install it with pip install "navig-voice[wake]" or use --energy',
        )
    if probe.module("openwakeword"):
        return "openwakeword"
    if probe.module("pvporcupine"):
        return "porcupine"
    raise ListenError(
        "no wake-word engine is installed",
        'pip install "navig-voice[wake]" (openWakeWord), or run with --energy '
        "(any speech above the threshold starts a turn)",
    )


def _asr_choice(probe: Probe, config: VoiceConfig) -> str:
    wanted = (config.asr_engine or "auto").strip().lower()
    if wanted not in ("", "auto"):
        if wanted in ("faster-whisper", "faster_whisper") and probe.module("faster_whisper"):
            return "faster-whisper"
        if wanted == "vosk" and probe.module("vosk"):
            return "vosk"
        raise ListenError(
            f"speech-to-text engine {wanted!r} is not installed",
            'pip install "navig-voice[asr]" (faster-whisper) or "navig-voice[vosk]"',
        )
    if probe.module("faster_whisper"):
        return "faster-whisper"
    if probe.module("vosk"):
        return "vosk"
    raise ListenError(
        "no speech-to-text engine is installed",
        'pip install "navig-voice[asr]" (faster-whisper) or "navig-voice[vosk]"',
    )


def build_stack(
    config: VoiceConfig,
    engine: Any,
    tts: TtsManager,
    *,
    probe: Probe | None = None,
    energy: bool = False,
) -> ListenStack:
    """Build the loop, or raise :class:`ListenError` with the exact install hint."""
    probe = probe or Probe()
    missing = missing_capabilities(probe, energy=energy)
    if missing:
        keys = {capability.key for capability in missing}
        if "wake" in keys and not energy and config.wake_engine not in ("", "auto"):
            _wake_choice(probe, config, energy=energy)
        if "asr" in keys and config.asr_engine not in ("", "auto"):
            _asr_choice(probe, config)
        labels = ", ".join(capability.label for capability in missing)
        raise ListenError(
            f"the audio loop needs: {labels}",
            install_hint(missing),
        )
    wake_name = _wake_choice(probe, config, energy=energy)
    asr_name = _asr_choice(probe, config)
    detector: Any
    if wake_name == "openwakeword":
        detector = OpenWakeWordDetector(config)
    elif wake_name == "porcupine":
        detector = PorcupineDetector(config)
    else:
        detector = EnergyDetector(config)
    if asr_name == "faster-whisper":
        transcriber: Any = FasterWhisperTranscriber(config)
    else:
        transcriber = VoskTranscriber(config)
    return ListenStack(
        config=config,
        wake_name=wake_name,
        asr_name=asr_name,
        detector=detector,
        recorder=SoundDeviceRecorder(config),
        transcriber=transcriber,
        speaker=TtsSpeaker(tts),
    )


def listen_loop(
    stack: ListenStack,
    engine: Any,
    *,
    once: bool = False,
    max_turns: int | None = None,
    printer: Callable[[str], None] = print,
) -> int:
    """Run turns until Ctrl+C, one turn (``once``), or ``max_turns``."""
    turns = 0
    persona = getattr(getattr(engine, "config", None), "persona_name", "NAVIG")
    try:
        while True:
            if not stack.wait_for_wake():
                continue
            audio = stack.record()
            text = stack.transcribe(audio).strip()
            if not text:
                printer("(didn't catch that)")
                continue
            printer(f"You: {text}")
            reply = engine.ask(text)
            printer(f"{persona}: {reply.speech}")
            try:
                stack.speak(reply.speech)
            except Exception as exc:  # noqa: BLE001 - speech must never end the loop
                printer(f"(speech failed: {type(exc).__name__}: {exc})")
            for due in engine.due_announcements():
                printer(f"{persona}: {due.speech}")
                try:
                    stack.speak(due.speech)
                except Exception as exc:  # noqa: BLE001
                    printer(f"(speech failed: {type(exc).__name__}: {exc})")
            turns += 1
            if once or (max_turns is not None and turns >= max_turns):
                return turns
    except KeyboardInterrupt:
        printer("")
        return turns


__all__ = [
    "CAPABILITIES",
    "EnergyDetector",
    "FasterWhisperTranscriber",
    "ListenError",
    "ListenStack",
    "OpenWakeWordDetector",
    "PorcupineDetector",
    "SoundDeviceRecorder",
    "TtsSpeaker",
    "VoskTranscriber",
    "build_stack",
    "install_hint",
    "listen_loop",
    "missing_capabilities",
]
