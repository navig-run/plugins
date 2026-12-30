"""Companion speech — the voice follows the line's language."""

from __future__ import annotations

import sys
import types

import pytest

from navig_companion import voice as voice_mod

pytest.importorskip("navig_audio.voice.tts")

from navig_audio.voice.tts import TTSProvider  # noqa: E402


def test_automatic_voice_follows_the_language():
    # Regression: with no voice named, a Russian line went to the engine's
    # default (English) Edge voice — it came out English or Edge refused it.
    assert voice_mod._voice_for(TTSProvider.EDGE, "ru").startswith("ru-RU-")
    assert voice_mod._voice_for(TTSProvider.EDGE, "fr").startswith("fr-FR-")
    assert voice_mod._voice_for(TTSProvider.EDGE, None) is None


class _Result:
    success = False
    audio_path = None
    error = "stub"


class _FakeTTS:
    def __init__(self) -> None:
        self.config = types.SimpleNamespace(provider=TTSProvider.EDGE)
        self.calls: list[dict] = []

    async def synthesize(self, text, **kwargs):  # noqa: ANN001, ANN003
        self.calls.append(kwargs)
        return _Result()


def _speak_with(monkeypatch, **kwargs):  # noqa: ANN001, ANN003
    fake = _FakeTTS()
    tts_mod = sys.modules["navig_audio.voice.tts"]
    monkeypatch.setattr(tts_mod, "get_tts", lambda: fake)
    voice_mod.speak("Выпей воды.", play=False, **kwargs)
    return fake.calls[-1]


def test_speak_names_the_language_voice_when_none_is_pinned(monkeypatch):
    call = _speak_with(monkeypatch, lang="ru")
    assert call["voice"].startswith("ru-RU-")
    assert call["lang"] == "ru"


def test_a_pinned_voice_is_never_replaced(monkeypatch):
    call = _speak_with(monkeypatch, lang="ru", voice="ogi2DyUAKJb7CEdqqvlU", provider="elevenlabs")
    assert call["voice"] == "ogi2DyUAKJb7CEdqqvlU"
    assert call["provider"] == TTSProvider.ELEVENLABS

