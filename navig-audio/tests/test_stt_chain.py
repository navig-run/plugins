"""Speech-to-text default chain — an account failure moves on, and stays skipped.

Measured on the operator's install (2026-12-13): OpenAI answered 429
`credit_balance_exhausted` and Deepgram 403 `INSUFFICIENT_PERMISSIONS`, so every
dictation fell to on-device Whisper "base" — which garbled Russian ("напомним",
"насчетчета") where ElevenLabs Scribe was exact.
"""

from __future__ import annotations

import asyncio

import pytest

from navig_audio.voice import stt as stt_mod
from navig_audio.voice.stt import STT, STTConfig, STTProvider, STTResult


@pytest.fixture(autouse=True)
def _no_bench_leak():
    stt_mod._benched_until.clear()
    yield
    stt_mod._benched_until.clear()


def _engine(monkeypatch, outcomes: dict[STTProvider, STTResult]) -> tuple[STT, list[STTProvider]]:
    calls: list[STTProvider] = []

    async def fake(self, audio_path, provider, language, **kwargs):  # noqa: ANN001, ANN003
        calls.append(provider)
        return outcomes[provider]

    monkeypatch.setattr(STT, "_transcribe_with_provider", fake)
    return STT(), calls


def _clip(tmp_path):
    p = tmp_path / "clip.webm"
    p.write_bytes(b"\x1aE\xdf\xa3fake")
    return p


def test_default_chain_reaches_scribe_before_on_device():
    cfg = STTConfig()
    assert cfg.provider is STTProvider.WHISPER_API
    assert cfg.fallback_providers == [STTProvider.ELEVENLABS, STTProvider.WHISPER_LOCAL]
    assert cfg.whisper_model == "gpt-4o-mini-transcribe"


def test_out_of_credits_falls_through_and_is_skipped_next_time(monkeypatch, tmp_path):
    no_credit = STTResult(success=False, error='Whisper API error 429: {"code": "credit_balance_exhausted"}')
    ok = STTResult(success=True, text="Слушай, напомни мне завтра")
    engine, calls = _engine(
        monkeypatch,
        {STTProvider.WHISPER_API: no_credit, STTProvider.ELEVENLABS: ok, STTProvider.WHISPER_LOCAL: ok},
    )
    first = asyncio.run(engine.transcribe(_clip(tmp_path)))
    assert first.success and calls == [STTProvider.WHISPER_API, STTProvider.ELEVENLABS]

    calls.clear()
    second = asyncio.run(engine.transcribe(_clip(tmp_path)))
    assert second.success and calls == [STTProvider.ELEVENLABS]  # no second wait on OpenAI


def test_a_transient_error_is_not_benched(monkeypatch, tmp_path):
    flaky = STTResult(success=False, error="Whisper API timeout")
    ok = STTResult(success=True, text="ok")
    engine, calls = _engine(
        monkeypatch,
        {STTProvider.WHISPER_API: flaky, STTProvider.ELEVENLABS: ok, STTProvider.WHISPER_LOCAL: ok},
    )
    asyncio.run(engine.transcribe(_clip(tmp_path)))
    calls.clear()
    asyncio.run(engine.transcribe(_clip(tmp_path)))
    assert calls[0] is STTProvider.WHISPER_API


def test_a_named_provider_is_always_tried(monkeypatch, tmp_path):
    no_credit = STTResult(success=False, error="insufficient_quota")
    engine, calls = _engine(monkeypatch, {STTProvider.WHISPER_API: no_credit})
    stt_mod._bench_if_account_error(STTProvider.WHISPER_API, "insufficient_quota")
    result = asyncio.run(engine.transcribe(_clip(tmp_path), provider=STTProvider.WHISPER_API))
    assert calls == [STTProvider.WHISPER_API]
    assert "insufficient_quota" in (result.error or "")
