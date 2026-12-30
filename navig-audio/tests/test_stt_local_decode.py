"""Local faster-whisper must get decoded samples, not a path.

Given a path, faster-whisper 1.2.x opens it with ``av.open(..., metadata_errors=...)``,
an argument PyAV 14+ removed — so on a current PyAV every file failed with
"open() got an unexpected keyword argument 'metadata_errors'" and offline
transcription silently returned nothing (found on a TikTok whose speech came back
empty while the Whisper API was rate-limited). The provider now decodes with ffmpeg
and hands over the array; the path stays the fallback when decoding is impossible.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from navig_audio.voice import stt as stt_mod
from navig_audio.voice.stt import STT, STTConfig, STTProvider


def _install_fake_faster_whisper(monkeypatch) -> list:
    seen: list = []

    class _Seg:
        start, end, text = 0.0, 1.0, " law of the mirror "

    class _Model:
        def __init__(self, *a, **kw):
            pass

        def transcribe(self, source, **kw):
            seen.append(source)
            return iter([_Seg()]), types.SimpleNamespace(language="en")

    fake = types.ModuleType("faster_whisper")
    fake.WhisperModel = _Model  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", fake)
    monkeypatch.setattr(stt_mod, "_WHISPER_MODELS", {})
    return seen


def _run(path: Path):
    cfg = STTConfig(provider=STTProvider.WHISPER_LOCAL)
    return asyncio.run(STT(config=cfg)._transcribe_whisper_local(path, None))


def test_decoded_samples_reach_faster_whisper_not_the_path(monkeypatch, tmp_path):
    seen = _install_fake_faster_whisper(monkeypatch)
    samples = object()
    monkeypatch.setattr(stt_mod, "_decode_pcm16k", lambda p: samples)
    result = _run(tmp_path / "a.wav")
    assert result.success and result.text == "law of the mirror"
    assert seen == [samples], f"faster-whisper got {seen!r}, not the decoded samples"


def test_path_is_the_fallback_when_decoding_is_impossible(monkeypatch, tmp_path):
    seen = _install_fake_faster_whisper(monkeypatch)
    monkeypatch.setattr(stt_mod, "_decode_pcm16k", lambda p: None)
    assert _run(tmp_path / "a.wav").success
    assert seen == [str(tmp_path / "a.wav")]


def test_decode_without_ffmpeg_returns_none(monkeypatch, tmp_path):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert stt_mod._decode_pcm16k(tmp_path / "a.wav") is None


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_decode_yields_mono_16k_float32(tmp_path):
    np = pytest.importorskip("numpy")
    wav = tmp_path / "tone.wav"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
         "sine=frequency=440:duration=0.5:sample_rate=44100", "-ac", "2", str(wav)],
        check=True, timeout=60,
    )
    pcm = stt_mod._decode_pcm16k(wav)
    assert pcm is not None and pcm.dtype == np.float32
    assert abs(pcm.size - 8000) < 200  # 0.5 s at 16 kHz, mono
    assert stt_mod._decode_pcm16k(tmp_path / "missing.wav") is None


def test_all_providers_failing_is_logged(monkeypatch, caplog):
    async def _fail(self, path, **kw):
        return stt_mod.STTResult(success=False, error="Whisper API error 429")

    monkeypatch.setattr(STT, "transcribe", _fail)
    monkeypatch.setattr(stt_mod, "_default_stt", None)
    logger = stt_mod.logging.getLogger(stt_mod.__name__)
    monkeypatch.setattr(logger, "propagate", True)
    with caplog.at_level("WARNING", logger=stt_mod.__name__):
        assert asyncio.run(stt_mod.transcribe("x.wav")) is None
    assert "429" in caplog.text


def test_podcast_word_timing_gets_decoded_samples_too(monkeypatch, tmp_path):
    """The podcast editor calls faster-whisper directly; it had the same PyAV break."""
    from navig_audio.lab import podcast_edit

    seen: list = []

    class _Word:
        word, start, end = " law", 0.0, 0.4

    class _Seg:
        words = [_Word()]

    class _Model:
        def __init__(self, *a, **kw):
            pass

        def transcribe(self, source, **kw):
            seen.append(source)
            return iter([_Seg()]), types.SimpleNamespace(language="en", duration=1.0)

    fake = types.ModuleType("faster_whisper")
    fake.WhisperModel = _Model  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", fake)
    marker = object()
    monkeypatch.setattr(stt_mod, "decode_pcm16k", lambda p: marker)
    words, lang, dur = podcast_edit.transcribe_words(tmp_path / "ep.wav")
    assert seen == [marker]
    assert words == [{"word": "law", "start": 0.0, "end": 0.4}] and lang == "en"

    monkeypatch.setattr(stt_mod, "decode_pcm16k", lambda p: None)
    podcast_edit.transcribe_words(tmp_path / "ep.wav")
    assert seen[-1] == str(tmp_path / "ep.wav")
