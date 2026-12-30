"""Text to speech: local engines first, honest delegation second.

Order on ``auto`` (the first available wins):

``windows-sapi`` · ``pyttsx3`` · ``piper`` · ``edge-tts`` · ``macos-say`` ·
``espeak`` · then the delegated speakers ``navig-home`` and ``navig-alexa``.

A local engine runs on this machine with no network. ``edge-tts`` is the one
exception: it is Microsoft's cloud voice, so it is *never* used unless the
operator explicitly asks for it (``--engine edge-tts``) — document that choice.

Nothing here claims success it did not observe: ``say`` reports the engine that
actually spoke, and a delegation only counts when ``navig home speak`` reports a
delivered channel (or ``navig alexa speak`` exits with ``ok``). A missing engine
produces the exact install hint from :attr:`TtsEngineInfo.hint`.
"""

from __future__ import annotations

import base64
import logging
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from navig_voice.config import VoiceConfig
from navig_voice.home import CommandResult, failure_detail, json_payload, one_line
from navig_voice.probes import Probe

try:  # NAVIG's canonical windowless-spawn helper; this plugin also runs standalone
    from navig.platform.process import spawn_kwargs
except ImportError:  # pragma: no cover - standalone without navig core
    def spawn_kwargs(**_kwargs: object) -> dict[str, object]:
        return {}

_log = logging.getLogger(__name__)

MAX_SPEECH_CHARS = 600
_CULTURES = {"en": "en-US", "fr": "fr-FR", "ru": "ru-RU"}
#: Engines that can write a file, which a speaker needs to choose its output.
RENDERERS = ("piper", "windows-sapi", "macos-say", "espeak")

Runner = Callable[[list[str], float, str | None], CommandResult]


@dataclass(frozen=True)
class TtsRequest:
    """One utterance to speak."""

    text: str
    voice: str = ""
    room: str = ""
    rate: int = 0
    #: ``en``/``fr``/``ru``: picks a matching voice when none is named.
    language: str = ""
    #: Write a WAV here instead of playing it.
    target: Path | None = None


@dataclass
class TtsResult:
    """What actually happened."""

    ok: bool
    engine: str = ""
    text: str = ""
    detail: str = ""
    hint: str = ""
    voice: str = ""
    dry_run: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "engine": self.engine,
            "text": self.text,
            "detail": self.detail,
            "hint": self.hint,
            "voice": self.voice,
            "dry_run": self.dry_run,
        }


@dataclass
class TtsRuntime:
    """The seams an engine implementation may use (all injectable in tests)."""

    probe: Probe
    config: VoiceConfig
    runner: Runner
    home: Any = None

    def path_of(self, name: str) -> str:
        return self.probe.path_of(name)


@dataclass(frozen=True)
class TtsEngineInfo:
    """One selectable engine and how to find it."""

    name: str
    kind: str  # "local" | "delegated" | "cloud"
    description: str
    hint: str
    probe: Callable[[TtsRuntime], tuple[bool, str]]
    platforms: tuple[str, ...] = ()

    def describe(self, runtime: TtsRuntime) -> dict[str, Any]:
        if self.platforms and runtime.probe.platform() not in self.platforms:
            return {
                "name": self.name,
                "kind": self.kind,
                "description": self.description,
                "available": False,
                "detail": f"not available on {runtime.probe.platform()}",
                "hint": "",
            }
        available, detail = self.probe(runtime)
        return {
            "name": self.name,
            "kind": self.kind,
            "description": self.description,
            "available": bool(available),
            "detail": detail,
            "hint": "" if available else self.hint,
        }


def run_process(argv: list[str], timeout: float = 60.0, stdin_text: str | None = None) -> CommandResult:
    """Run an engine/player command (list form, optional stdin) and capture text."""
    try:
        from navig_sdk.host import run_text  # noqa: PLC0415 - optional standalone
    except ImportError:
        run_text = None
    if run_text is not None:
        try:
            process = run_text(argv, timeout=timeout, input=stdin_text)
        except FileNotFoundError:
            return CommandResult(ok=False, returncode=127, missing=True)
        except subprocess.TimeoutExpired:
            return CommandResult(ok=False, returncode=124, timed_out=True)
        return CommandResult(
            ok=process.returncode == 0,
            stdout=process.stdout or "",
            stderr=process.stderr or "",
            returncode=process.returncode,
        )
    try:
        process = subprocess.run(  # noqa: S603 - fixed argv list, no shell
            argv,
            input=stdin_text.encode("utf-8") if stdin_text is not None else None,
            capture_output=True,
            timeout=timeout,
            check=False,
            **spawn_kwargs(),
        )
    except FileNotFoundError:
        return CommandResult(ok=False, returncode=127, missing=True)
    except subprocess.TimeoutExpired:
        return CommandResult(ok=False, returncode=124, timed_out=True)
    return CommandResult(
        ok=process.returncode == 0,
        stdout=(process.stdout or b"").decode("utf-8", "replace"),
        stderr=(process.stderr or b"").decode("utf-8", "replace"),
        returncode=process.returncode,
    )


def _player(runtime: TtsRuntime) -> str:
    for name in ("ffplay", "mpv", "afplay"):
        if runtime.probe.command(name):
            return runtime.path_of(name)
    return ""


def _probe_sapi(runtime: TtsRuntime) -> tuple[bool, str]:
    if runtime.probe.platform() != "win32":
        return False, "not Windows"
    shell = _powershell(runtime)
    return (bool(shell), "System.Speech via PowerShell" if shell else "PowerShell was not found")


def _powershell(runtime: TtsRuntime) -> str:
    for name in ("powershell", "pwsh"):
        if runtime.probe.command(name):
            return runtime.path_of(name)
    return ""


def _probe_pyttsx3(runtime: TtsRuntime) -> tuple[bool, str]:
    return (
        runtime.probe.module("pyttsx3"),
        "pyttsx3 installed" if runtime.probe.module("pyttsx3") else "pyttsx3 is not installed",
    )


def _probe_piper(runtime: TtsRuntime) -> tuple[bool, str]:
    if not runtime.probe.command("piper"):
        return False, "the piper command is not installed"
    if not runtime.config.piper_model:
        return False, "set plugins.voice.tts.piper_model to an .onnx voice"
    return True, f"piper with {Path(runtime.config.piper_model).name}"


def _probe_edge(runtime: TtsRuntime) -> tuple[bool, str]:
    if not runtime.probe.module("edge_tts"):
        return False, "edge-tts is not installed"
    if not _player(runtime):
        return False, "edge-tts renders MP3; install ffmpeg (ffplay), mpv or afplay to play it"
    return True, "edge-tts (cloud voice, opt-in only)"


def _probe_macos(runtime: TtsRuntime) -> tuple[bool, str]:
    if runtime.probe.platform() != "darwin":
        return False, "not macOS"
    return (runtime.probe.command("say"), "the built-in say command")


def _probe_espeak(runtime: TtsRuntime) -> tuple[bool, str]:
    for name in ("espeak-ng", "espeak"):
        if runtime.probe.command(name):
            return True, f"{name} installed"
    return False, "install espeak-ng (apt install espeak-ng)"


def _probe_home(runtime: TtsRuntime) -> tuple[bool, str]:
    if runtime.home is None:
        return False, "navig-home is not available"
    try:
        available = bool(runtime.home.available())
    except Exception:  # noqa: BLE001 - a probe must not crash the doctor
        available = False
    return (available, "navig home speak" if available else "navig-home is not installed")


def _probe_alexa(runtime: TtsRuntime) -> tuple[bool, str]:
    try:
        result = runtime.runner(
            [runtime.config.navig_bin, "alexa", "--help"], 5.0, None
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False, "navig alexa is not installed"
    return (
        result.ok and not result.missing,
        "navig alexa speak" if result.ok else "navig-alexa is not installed",
    )


ENGINES: tuple[TtsEngineInfo, ...] = (
    TtsEngineInfo(
        name="windows-sapi",
        kind="local",
        description="Windows System.Speech through PowerShell: instant, offline, no install.",
        hint="Windows only; install nothing. On another OS pick another engine.",
        probe=_probe_sapi,
        platforms=("win32",),
    ),
    TtsEngineInfo(
        name="pyttsx3",
        kind="local",
        description="Cross-platform pyttsx3 (SAPI on Windows, NSSpeechSynthesizer on macOS).",
        hint='pip install "navig-voice[tts]"',
        probe=_probe_pyttsx3,
    ),
    TtsEngineInfo(
        name="piper",
        kind="local",
        description="Piper neural voices: fully offline, a WAV out, plays on this machine.",
        hint=(
            'pip install "navig-voice[tts]" and set plugins.voice.tts.piper_model to an .onnx voice'
        ),
        probe=_probe_piper,
    ),
    TtsEngineInfo(
        name="edge-tts",
        kind="cloud",
        description="Microsoft Edge neural voices. CLOUD, opt-in with --engine edge-tts only.",
        hint='pip install "navig-voice[tts]" and install ffmpeg for playback',
        probe=_probe_edge,
    ),
    TtsEngineInfo(
        name="macos-say",
        kind="local",
        description="The built-in macOS say command.",
        hint="macOS only; install nothing.",
        probe=_probe_macos,
        platforms=("darwin",),
    ),
    TtsEngineInfo(
        name="espeak",
        kind="local",
        description="espeak-ng on Linux: always available, robotic but local.",
        hint="sudo apt install espeak-ng",
        probe=_probe_espeak,
        platforms=("linux",),
    ),
    TtsEngineInfo(
        name="navig-home",
        kind="delegated",
        description="Speak through the house speakers via navig home speak (HA TTS / Telegram).",
        hint="install navig-home and configure Home Assistant TTS or Telegram",
        probe=_probe_home,
    ),
    TtsEngineInfo(
        name="navig-alexa",
        kind="delegated",
        description="Speak through Alexa speakers via navig alexa speak.",
        hint="install navig-alexa and log in with alexapy (navig alexa setup)",
        probe=_probe_alexa,
    ),
)

ENGINE_NAMES: tuple[str, ...] = tuple(engine.name for engine in ENGINES)

INSTALL_HINT = (
    'pip install "navig-voice[tts]"  (piper, edge-tts, pyttsx3) · Windows needs nothing '
    "(System.Speech) · or install navig-home / navig-alexa to speak through the house"
)


def _engine_by_name(name: str) -> TtsEngineInfo | None:
    for engine in ENGINES:
        if engine.name == name:
            return engine
    return None


def _is_available(engine: TtsEngineInfo, runtime: TtsRuntime) -> bool:
    if engine.platforms and runtime.probe.platform() not in engine.platforms:
        return False
    return bool(engine.probe(runtime)[0])


def _wav_play(path: Path, runtime: TtsRuntime) -> CommandResult:
    """Play a rendered WAV: winsound on Windows, afplay on macOS, a player elsewhere."""
    if runtime.probe.platform() == "win32":
        try:
            import winsound  # noqa: PLC0415 - stdlib on Windows only

            winsound.PlaySound(str(path), winsound.SND_FILENAME)
            return CommandResult(ok=True)
        except Exception as exc:  # noqa: BLE001 - fall through to an external player
            _log.debug("winsound could not play the file: %s", exc)
    player = _player(runtime)
    if player:
        return runtime.runner([player, str(path)], 60.0, None)
    return CommandResult(ok=False, stderr="no audio player found (ffplay, mpv or afplay)")


class TtsManager:
    """Selects a speech engine and reports exactly which one spoke."""

    def __init__(
        self,
        *,
        config: VoiceConfig | None = None,
        probe: Probe | None = None,
        runner: Runner | None = None,
        home: Any = None,
        engines: tuple[TtsEngineInfo, ...] = ENGINES,
    ) -> None:
        self.config = config or VoiceConfig.load()
        self.probe = probe or Probe()
        self._runner: Runner = runner or run_process
        self.home = home
        self.engines = engines

    def runtime(self) -> TtsRuntime:
        return TtsRuntime(probe=self.probe, config=self.config, runner=self._runner, home=self.home)

    def describe(self) -> list[dict[str, Any]]:
        runtime = self.runtime()
        return [engine.describe(runtime) for engine in self.engines]

    def _auto_candidates(self, runtime: TtsRuntime) -> list[TtsEngineInfo]:
        """Local engines first; delegated speakers only when no local one exists.

        ``edge-tts`` is deliberately excluded: it is a cloud voice and runs only
        when the operator names it with ``--engine edge-tts``.
        """
        local = [
            engine
            for engine in self.engines
            if engine.kind == "local" and _is_available(engine, runtime)
        ]
        if local:
            return local
        return [
            engine
            for engine in self.engines
            if engine.kind == "delegated" and _is_available(engine, runtime)
        ]

    def available(self) -> list[str]:
        runtime = self.runtime()
        return [engine.name for engine in self.engines if _is_available(engine, runtime)]

    def engine_hint(self, name: str) -> str:
        info = _engine_by_name(name)
        return info.hint if info is not None else INSTALL_HINT

    def say(
        self,
        text: str,
        *,
        engine: str = "auto",
        voice: str = "",
        room: str = "",
        dry_run: bool = False,
    ) -> TtsResult:
        """Speak *text* with the first usable engine (or the named one)."""
        message = one_line(text, MAX_SPEECH_CHARS)
        if not message:
            return TtsResult(ok=False, detail="nothing to say", hint="")
        runtime = self.runtime()
        target_voice = voice or self.config.tts_voice
        wanted = str(engine or "auto").strip().lower()
        if wanted not in ("", "auto"):
            info = _engine_by_name(wanted)
            if info is None:
                return TtsResult(
                    ok=False,
                    engine=wanted,
                    text=message,
                    detail=f"unknown engine {wanted!r}",
                    hint="engines: " + ", ".join(ENGINE_NAMES),
                )
            available, detail = info.probe(runtime)
            if not _is_available(info, runtime):
                return TtsResult(
                    ok=False,
                    engine=info.name,
                    text=message,
                    detail=detail,
                    hint=info.hint,
                )
            candidates = [info]
        else:
            candidates = self._auto_candidates(runtime)
        if not candidates:
            return TtsResult(
                ok=False,
                text=message,
                detail="no speech engine is available on this machine",
                hint=INSTALL_HINT,
            )
        if dry_run:
            chosen = candidates[0]
            return TtsResult(
                ok=True,
                engine=chosen.name,
                text=message,
                detail=f"would speak via {chosen.name}",
                voice=target_voice,
                dry_run=True,
            )
        problems: list[str] = []
        hints: list[str] = []
        for info in candidates:
            request = TtsRequest(text=message, voice=target_voice, room=room)
            try:
                result = self._speak(info, request, runtime)
            except Exception as exc:  # noqa: BLE001 - one engine failing is not the turn
                _log.debug("tts engine %s raised: %s", info.name, exc)
                result = TtsResult(
                    ok=False,
                    engine=info.name,
                    text=message,
                    detail=f"{type(exc).__name__}: {exc}",
                    hint=info.hint,
                )
            if result.ok:
                return result
            problems.append(f"{info.name}: {result.detail}")
            if result.hint:
                hints.append(result.hint)
        return TtsResult(
            ok=False,
            text=message,
            detail="; ".join(problems),
            hint=hints[0] if hints else INSTALL_HINT,
        )

    def render(self, text: str, target: Path, *, language: str = "") -> TtsResult:
        """Speak into a WAV file with a local engine, so the caller picks the output."""
        message = one_line(text, 1200)
        runtime = self.runtime()
        wanted = str(self.config.tts_engine or "auto").strip().lower()
        problem = "no local speech engine is available on this machine"
        for name in RENDERERS:
            info = _engine_by_name(name)
            if info is None or wanted not in ("", "auto", name) or not _is_available(info, runtime):
                continue
            result = self._speak(info, TtsRequest(message, voice=self.config.tts_voice, language=language,
                                                  target=target), runtime)
            if result.ok and target.exists():
                return result
            problem = f"{name}: {result.detail}"
        return TtsResult(False, "", message, problem, hint=INSTALL_HINT)

    # ── engine implementations ───────────────────────────────────────────

    # Explicit names so a dead engine implementation is visible to the source
    # guards (which cannot follow the dynamic ``getattr`` below on their own).
    _SPEAK_HANDLERS: dict[str, str] = {
        "windows-sapi": "_speak_windows_sapi",
        "pyttsx3": "_speak_pyttsx3",
        "piper": "_speak_piper",
        "edge-tts": "_speak_edge_tts",
        "macos-say": "_speak_macos_say",
        "espeak": "_speak_espeak",
        "navig-home": "_speak_navig_home",
        "navig-alexa": "_speak_navig_alexa",
    }

    def _speak(self, info: TtsEngineInfo, request: TtsRequest, runtime: TtsRuntime) -> TtsResult:
        handler_name = self._SPEAK_HANDLERS.get(info.name)
        handler = getattr(self, handler_name, None) if handler_name else None
        if handler is None:  # pragma: no cover - every engine below defines one
            return TtsResult(False, info.name, request.text, "this engine is not implemented")
        return handler(request, runtime)

    def _speak_windows_sapi(self, request: TtsRequest, runtime: TtsRuntime) -> TtsResult:
        shell = _powershell(runtime)
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        )
        if request.voice:
            safe = request.voice.replace("'", "''")
            script += (
                "try { $v = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Name -like "
                f"'*{safe}*' }} | Select-Object -First 1; if ($v) {{ "
                "$s.SelectVoice($v.VoiceInfo.Name) } } catch { }; "
            )
        elif request.language in _CULTURES:
            script += (
                "try { $s.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::NotSet, "
                "[System.Speech.Synthesis.VoiceAge]::NotSet, 0, "
                f"[Globalization.CultureInfo]'{_CULTURES[request.language]}') }} catch {{ }}; "
            )
        if request.target is not None:
            path = base64.b64encode(str(request.target).encode("utf-8")).decode("ascii")
            script += ("$s.SetOutputToWaveFile([Text.Encoding]::UTF8.GetString("
                       f"[Convert]::FromBase64String('{path}'))); ")
        payload = base64.b64encode(request.text.encode("utf-8")).decode("ascii")
        script += f"$t = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{payload}')); "
        script += "$s.Speak($t); $s.Dispose();"
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        result = runtime.runner(
            [shell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded], 120.0, None
        )
        detail = "System.Speech" if result.ok else failure_detail(result, "System.Speech")
        return TtsResult(result.ok, "windows-sapi", request.text, detail, voice=request.voice)

    def _speak_pyttsx3(self, request: TtsRequest, runtime: TtsRuntime) -> TtsResult:
        import pyttsx3  # noqa: PLC0415 - optional extra

        synth = pyttsx3.init()
        if request.voice:
            wanted = request.voice.casefold()
            for candidate in synth.getProperty("voices"):
                label = " ".join(
                    str(part)
                    for part in (getattr(candidate, "id", ""), getattr(candidate, "name", ""))
                ).casefold()
                if wanted in label:
                    synth.setProperty("voice", candidate.id)
                    break
        synth.say(request.text)
        synth.runAndWait()
        return TtsResult(True, "pyttsx3", request.text, "pyttsx3", voice=request.voice)

    def _speak_piper(self, request: TtsRequest, runtime: TtsRuntime) -> TtsResult:
        model = runtime.config.piper_model
        if not model:
            return TtsResult(False, "piper", request.text, "no piper model configured",
                             hint='set plugins.voice.tts.piper_model to an .onnx voice')
        target = request.target or Path(tempfile.gettempdir()) / f"navig-voice-{int(time.time())}.wav"
        piper = runtime.path_of("piper")
        result = runtime.runner(
            [piper, "--model", model, "--output_file", str(target)], 120.0, request.text
        )
        if not result.ok:
            return TtsResult(
                False, "piper", request.text, failure_detail(result, "piper"),
                hint="check the model path: navig assistant doctor",
            )
        if not target.exists():
            return TtsResult(
                False, "piper", request.text, "piper wrote no audio file",
                hint="check the model path: navig assistant doctor",
            )
        if request.target is not None:
            return TtsResult(True, "piper", request.text, "piper (offline)", voice=request.voice)
        played = _wav_play(target, runtime)
        detail = "piper (offline)" if played.ok else failure_detail(played, "audio playback")
        try:
            target.unlink()
        except OSError:
            pass
        return TtsResult(played.ok, "piper", request.text, detail, voice=request.voice)

    def _speak_edge_tts(self, request: TtsRequest, runtime: TtsRuntime) -> TtsResult:
        target = Path(tempfile.gettempdir()) / f"navig-voice-{int(time.time())}.mp3"
        voice = request.voice or "en-US-AriaNeural"
        result = runtime.runner(
            [sys.executable, "-m", "edge_tts", "--text", request.text, "--voice", voice,
             "--write-media", str(target)],
            120.0,
            None,
        )
        if not result.ok:
            return TtsResult(
                False, "edge-tts", request.text, failure_detail(result, "edge-tts"),
                hint="this engine needs network access; it is cloud, opt-in only",
            )
        player = _player(runtime)
        if not player:
            return TtsResult(
                False, "edge-tts", request.text,
                "edge-tts rendered the audio but no player is installed",
                hint="install ffmpeg (ffplay) or mpv",
            )
        played = runtime.runner([player, str(target)], 120.0, None)
        detail = "edge-tts (cloud voice)" if played.ok else failure_detail(played, "audio playback")
        try:
            target.unlink()
        except OSError:
            pass
        return TtsResult(played.ok, "edge-tts", request.text, detail, voice=voice)

    def _speak_macos_say(self, request: TtsRequest, runtime: TtsRuntime) -> TtsResult:
        argv = [runtime.path_of("say")]
        if request.voice:
            argv += ["-v", request.voice]
        if request.target is not None:
            argv += ["-o", str(request.target), "--data-format=LEI16@22050"]
        argv.append(request.text)
        result = runtime.runner(argv, 120.0, None)
        return TtsResult(
            result.ok, "macos-say", request.text,
            "say" if result.ok else failure_detail(result, "say"), voice=request.voice,
        )

    def _speak_espeak(self, request: TtsRequest, runtime: TtsRuntime) -> TtsResult:
        command = "espeak-ng" if runtime.probe.command("espeak-ng") else "espeak"
        argv = [runtime.path_of(command)]
        if request.voice:
            argv += ["-v", request.voice]
        elif request.language:
            argv += ["-v", request.language]
        if request.target is not None:
            argv += ["-w", str(request.target)]
        argv.append(request.text)
        result = runtime.runner(argv, 120.0, None)
        return TtsResult(
            result.ok, "espeak", request.text,
            command if result.ok else failure_detail(result, command), voice=request.voice,
        )

    def _speak_navig_home(self, request: TtsRequest, runtime: TtsRuntime) -> TtsResult:
        if runtime.home is None:
            return TtsResult(False, "navig-home", request.text, "navig-home is unavailable",
                             hint="install navig-home")
        result = runtime.home.speak(request.text, request.room)
        payload = json_payload(result)
        delivered = payload.get("delivered") if isinstance(payload, dict) else None
        if result.ok and isinstance(delivered, list) and delivered:
            return TtsResult(
                True, "navig-home", request.text, f"navig home speak — {len(delivered)} channel(s)"
            )
        detail = failure_detail(result, "navig home speak")
        if result.ok:
            detail = "navig home speak reported no delivered channel"
        return TtsResult(
            False, "navig-home", request.text, detail,
            hint="configure Home Assistant TTS or Telegram: navig home providers",
        )

    def _speak_navig_alexa(self, request: TtsRequest, runtime: TtsRuntime) -> TtsResult:
        result = runtime.runner(
            [runtime.config.navig_bin, "alexa", "speak", request.text, "--json"], 30.0, None
        )
        payload = json_payload(result)
        ok = result.ok and (not isinstance(payload, dict) or bool(payload.get("ok")))
        detail = "navig alexa speak" if ok else failure_detail(result, "navig alexa speak")
        return TtsResult(
            ok, "navig-alexa", request.text, detail,
            hint="" if ok else "install navig-alexa and run navig alexa login",
        )


__all__ = [
    "ENGINES",
    "ENGINE_NAMES",
    "INSTALL_HINT",
    "TtsEngineInfo",
    "TtsManager",
    "TtsRequest",
    "TtsResult",
    "TtsRuntime",
    "run_process",
]
