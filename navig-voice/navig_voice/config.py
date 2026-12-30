"""navig-voice settings — NAVIG's plugin config when installed, env when it is not.

Settings live at **``plugins.voice.<key>``** in ``~/.navig/config.yaml`` (the
``navig_sdk.settings`` convention), not under the top-level ``voice:`` section:
NAVIG's own voice feature owns that section, and reading it here silently picked up
its ``voice.language`` default. ``NAVIG_VOICE_*`` environment variables override a
setting for one run.

No secret is ever printed: :meth:`VoiceConfig.public_dict` reports whether a server
token is configured, never the token.

The audio piece names its engines here too, so ``navig assistant doctor`` reports the
same values ``navig assistant listen`` will actually use.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from typing import Any

from navig_voice.i18n import LANGUAGES

PLUGIN_NAME = "voice"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8792
DEFAULT_MODEL = "navig-voice"
DEFAULT_WAKE_MODEL = "hey_jarvis"
DEFAULT_ASR_MODEL = "base"
SPEAKER_ASR_MODEL = "small"
DEFAULT_LISTEN_THRESHOLD = 0.006


def _env(*names: str) -> str:
    """First non-empty environment value among *names*."""
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def _setting(key: str, default: str = "") -> str:
    """``plugins.voice.<key>`` from NAVIG's config, or *default*."""
    try:
        from navig_sdk import settings  # noqa: PLC0415 - lazy, keeps --version fast
    except ImportError:  # pragma: no cover - navig-sdk is a declared dependency
        return default
    try:
        value: Any = settings.get(PLUGIN_NAME, key)
        if value is None and "." in key:
            # `navig config set plugins.voice.server.token …` writes nested mappings, while
            # the SDK reader looks a dotted key up whole. Accept both spellings.
            head, _, rest = key.partition(".")
            value = settings.get(PLUGIN_NAME, head)
            for part in rest.split("."):
                value = value.get(part) if isinstance(value, dict) else None
    except Exception:  # noqa: BLE001 - a broken config must not break the voice stack
        return default
    if value is None or isinstance(value, (dict, list)):
        return default
    text = str(value).strip()
    return text or default


def _media(key: str) -> Any:
    """``plugins.voice.media.<key>``: the approved stations or the library folders."""
    try:
        from navig_sdk import settings  # noqa: PLC0415

        media = settings.get(PLUGIN_NAME, "media")
    except Exception:  # noqa: BLE001 - same rule as :func:`_setting`
        return None
    return media.get(key) if isinstance(media, dict) else None


def _radio() -> dict[str, str]:
    raw = _media("radio")
    if not isinstance(raw, dict):
        return {}
    return {str(name): str(url) for name, url in raw.items() if str(name).strip() and str(url).strip()}


def _library() -> tuple[str, ...]:
    raw = _media("library")
    if isinstance(raw, str):
        raw = [raw]
    return tuple(str(item) for item in raw if str(item).strip()) if isinstance(raw, list) else ()


def _setting_float(key: str, default: float) -> float:
    text = _setting(key, "")
    if not text:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def _port(text: str, default: int) -> int:
    try:
        value = int(str(text).strip())
    except (TypeError, ValueError):
        return default
    return value if 1 <= value <= 65535 else default


#: The NAVIG Reflex profiles (``core/navig/reflex/profiles.py``). Unknown values fall
#: back to ``fast``: a typo must not silently pick the most conservative profile.
ROUTER_PROFILES = ("safe", "fast", "campaign")


def _router_profile(text: str) -> str:
    wanted = str(text or "").strip().lower()
    return wanted if wanted in ROUTER_PROFILES else "fast"


@dataclass(frozen=True)
class VoiceConfig:
    """Resolved settings. Construct directly in tests; :meth:`load` for real runs."""

    language: str = "auto"
    model: str = DEFAULT_MODEL
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    auth_token: str = ""
    navig_bin: str = "navig"
    home_timeout: float = 8.0
    #: The NAVIG Reflex profile used for a turn (`safe` · `fast` · `campaign`).
    router_profile: str = "fast"
    tts_engine: str = "auto"
    tts_voice: str = ""
    tts_room: str = ""
    piper_model: str = ""
    wake_engine: str = "auto"
    wake_model: str = DEFAULT_WAKE_MODEL
    listen_threshold: float = DEFAULT_LISTEN_THRESHOLD
    listen_max_seconds: float = 9.0
    listen_silence_seconds: float = 1.2
    asr_engine: str = "auto"
    asr_model: str = DEFAULT_ASR_MODEL
    asr_beam: int = 1
    vosk_model: str = ""
    persona_name: str = "NAVIG"
    #: How sure the wake-word model must be; lower hears more and errs more.
    wake_threshold: float = 0.5
    #: The spoken name of this computer, when it is not its network name.
    pc_name: str = ""
    #: Radio stations the owner approved, name → stream address.
    radio: dict[str, str] = field(default_factory=dict)
    #: Folders whose audio files may be played by name.
    library: tuple[str, ...] = ()

    @classmethod
    def load(cls) -> "VoiceConfig":
        """Read ``plugins.voice.*`` from NAVIG config, with ``NAVIG_VOICE_*`` overrides."""
        language = (_env("NAVIG_VOICE_LANGUAGE") or _setting("language", "auto")).lower()
        if language not in (*LANGUAGES, "auto"):
            language = "auto"
        return cls(
            language=language,
            model=_env("NAVIG_VOICE_MODEL") or _setting("model", DEFAULT_MODEL),
            host=_env("NAVIG_VOICE_HOST") or _setting("server.host", DEFAULT_HOST),
            port=_port(
                _env("NAVIG_VOICE_PORT") or _setting("server.port", str(DEFAULT_PORT)),
                DEFAULT_PORT,
            ),
            auth_token=_env("NAVIG_VOICE_TOKEN") or _setting("server.token", ""),
            navig_bin=_env("NAVIG_BIN") or _setting("navig_bin", "navig"),
            home_timeout=_setting_float("home_timeout", 8.0),
            router_profile=_router_profile(
                _env("NAVIG_VOICE_ROUTER_PROFILE") or _setting("router.profile", "fast")
            ),
            tts_engine=_env("NAVIG_VOICE_TTS_ENGINE") or _setting("tts.engine", "auto"),
            tts_voice=_env("NAVIG_VOICE_VOICE") or _setting("tts.voice", ""),
            tts_room=_setting("tts.room", ""),
            piper_model=_env("NAVIG_VOICE_PIPER_MODEL") or _setting("tts.piper_model", ""),
            wake_engine=_env("NAVIG_VOICE_WAKE_ENGINE") or _setting("wake.engine", "auto"),
            wake_model=_setting("wake.model", DEFAULT_WAKE_MODEL),
            listen_threshold=_setting_float("listen.threshold", DEFAULT_LISTEN_THRESHOLD),
            listen_max_seconds=_setting_float("listen.max_seconds", 9.0),
            listen_silence_seconds=_setting_float("listen.silence_seconds", 1.2),
            asr_engine=_env("NAVIG_VOICE_ASR_ENGINE") or _setting("asr.engine", "auto"),
            asr_model=_setting("asr.model", DEFAULT_ASR_MODEL),
            asr_beam=max(1, min(5, int(_setting_float("asr.beam", 1)))),
            vosk_model=_env("NAVIG_VOICE_VOSK_MODEL") or _setting("asr.vosk_model", ""),
            persona_name=_setting("persona.name", "NAVIG"),
            wake_threshold=min(0.95, max(0.1, _setting_float("wake.threshold", 0.5))),
            pc_name=_setting("pc.name", ""),
            radio=_radio(),
            library=_library(),
        )

    @classmethod
    def for_speaker(cls) -> "VoiceConfig":
        """The settings for a configured speaker: a more exact speech model, unless one is set.

        ``base`` garbles names and short French sentences too often to dictate notes with.
        """
        config = cls.load()
        return config if _setting("asr.model", "") else replace(config, asr_model=SPEAKER_ASR_MODEL)

    def with_overrides(self, **values: Any) -> "VoiceConfig":
        """A copy with the given fields replaced (unknown fields raise, as dataclasses do)."""
        return replace(self, **values)

    def public_dict(self) -> dict[str, Any]:
        """Settings safe to print in ``--json`` / status output (never the token)."""
        return {
            "language": self.language,
            "model": self.model,
            "host": self.host,
            "port": self.port,
            "auth_required": bool(self.auth_token),
            "navig_bin": self.navig_bin,
            "router_profile": self.router_profile,
            "tts_engine": self.tts_engine,
            "wake_engine": self.wake_engine,
            "wake_model": self.wake_model,
            "asr_engine": self.asr_engine,
            "asr_model": self.asr_model,
            "persona_name": self.persona_name,
        }
