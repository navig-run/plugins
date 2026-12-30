"""The generic voice pipeline hands the configured TTS provider to the engine."""

from __future__ import annotations

import pytest

from navig_audio.voice import tts as tts_mod
from navig_audio.voice.pipeline import PipelineConfig, VoicePipeline


@pytest.mark.parametrize(("name", "provider"), [
    ("mimo", tts_mod.TTSProvider.MIMO),
    ("openai", tts_mod.TTSProvider.OPENAI),
])
async def test_the_configured_provider_reaches_the_engine(monkeypatch, name, provider):
    seen: list = []

    async def synthesize(self, text, *a, **k):
        seen.append(self.config.provider)
        return tts_mod.TTSResult(success=False, error="stub")

    monkeypatch.setattr(tts_mod.TTS, "synthesize", synthesize)
    pipeline = VoicePipeline(config=PipelineConfig(tts_provider=name))
    assert await pipeline._call_tts("hello") is None
    assert seen == [provider], "the provider was silently swapped for another engine"
