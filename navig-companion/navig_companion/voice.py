"""Voice I/O for the companion: speak through navig-audio, transcribe answer audio.

All imports are lazy: the companion should start (and `navig companion --help`
should print) on an install without navig-audio, and fail one command later with
a clear install hint instead.
"""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)


class VoiceUnavailable(RuntimeError):
    """navig-audio (the TTS/STT engines) is not installed."""


def _require_audio() -> None:
    try:
        import navig_audio.voice.tts  # noqa: F401
    except ImportError as exc:
        raise VoiceUnavailable(
            "Reading aloud needs navig-audio. Install it: navig store install pip:navig-audio"
        ) from exc


def _voice_for(provider, lang: str | None) -> str | None:  # noqa: ANN001 — a TTSProvider
    """The catalog's voice for ``lang`` on ``provider`` — the gateway's own rule.

    The engine reads ``lang`` only for pronunciation; with no voice named it
    speaks its default (English) voice, so a Russian line either came out in an
    English voice or Edge refused it outright ("No audio was received").
    """
    if not lang:
        return None
    try:
        from navig_audio.voice import catalog as vc

        return vc.default_voice(provider, lang)
    except Exception:  # noqa: BLE001 — an older navig-audio: the engine default still speaks
        logger.debug("no catalog voice for %s/%s", provider, lang, exc_info=True)
        return None


def speak(
    text: str,
    *,
    voice: str | None = None,
    provider: str | None = None,
    lang: str | None = None,
    play: bool = True,
) -> bool:
    """Synthesize ``text`` and play it. Returns True when audio was produced."""
    if not text.strip():
        return False
    _require_audio()
    from navig_audio.voice.playback import play_sound
    from navig_audio.voice.tts import TTSProvider, get_tts

    provider_enum: TTSProvider | None = None
    if provider:
        try:
            provider_enum = TTSProvider(provider.lower())
        except ValueError as exc:
            raise ValueError(f"unknown TTS provider {provider!r}") from exc

    async def _run() -> bool:
        tts = get_tts()
        chosen = voice or _voice_for(provider_enum or tts.config.provider, lang)
        result = await tts.synthesize(text, provider=provider_enum, voice=chosen, lang=lang)
        if not result.success or not result.audio_path:
            logger.warning("TTS failed: %s", result.error)
            return False
        if play:
            return await play_sound(result.audio_path)
        return True

    return asyncio.run(_run())


def transcribe(path: str, *, lang: str | None = None) -> str:
    """Transcribe an audio file (used for voice answers recorded elsewhere)."""
    _require_audio()
    try:
        from navig.agent.voice_input import VoiceInputHandler
    except ImportError as exc:  # pragma: no cover - core always ships this
        raise VoiceUnavailable("transcription needs NAVIG core") from exc

    handler = VoiceInputHandler()
    result = asyncio.run(handler.transcribe(path))
    if not getattr(result, "success", False):
        return ""
    return str(getattr(result, "text", "") or "")


def voices() -> list[dict[str, str]]:
    """Available TTS voices, if the engine can enumerate them."""
    _require_audio()
    from navig_audio.voice.tts import get_tts

    async def _run() -> list[dict[str, str]]:
        return await get_tts().list_voices()

    return asyncio.run(_run())
