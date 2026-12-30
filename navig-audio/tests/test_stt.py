"""Speech-to-text must never pin a language nobody chose.

`STTConfig.language` shipped as a hard-coded ``"en"`` with ``detect_language``
off, and no caller passed a language — so every transcription in navig (the
TikTok Transcript button, the catalog's video→text, voice notes) was *told* the
audio was English. Russian speech came back decoded as English, and anything
built on that transcript inherited the wrong language too.

Detection is driven by the language being **absent**, not by flipping
``detect_language`` on, so the empty default is the whole mechanism.
"""

from __future__ import annotations


def test_stt_config_does_not_ship_a_language_default():
    from navig_audio.voice.stt import STTConfig

    assert STTConfig().language == "", (
        "a default language silently mistranscribes every non-English recording"
    )


def test_detection_is_not_achieved_by_defaulting_the_flag_on():
    """The flag stays off by default; an absent language is what asks for detect.

    Pinning both would make an explicitly configured language unreachable.
    """
    from navig_audio.voice.stt import STTConfig

    assert STTConfig().detect_language is False


# ── a pinned language arrives as a NAME; every provider wants a CODE ──────────
#
# The bug above was "nothing pinned inherits English". Its mirror image is
# "something pinned is refused": `user.language` is written by a human, so it
# holds "Russian", and Deepgram / the Whisper API / local Whisper all want an ISO
# code. Measured on a real clip via faster-whisper: `None` and `'ru'` transcribe,
# `'Russian'` fails with "'Russian' is not a valid language code" — so a pinned
# language was strictly WORSE than pinning nothing, which is the opposite of what
# a preference is for.
#
# This is the second of navig's two STT entry points (the video-transcript path;
# `navig.agent.voice_input` is the other) and both convert at their own seam.


async def _lang_reaching_the_provider(monkeypatch, tmp_path, pinned):
    """Run STT.transcribe and report the language string the provider was handed."""
    from navig_audio.voice.stt import STT, STTConfig, STTProvider, STTResult

    clip = tmp_path / "a.wav"
    clip.write_bytes(b"\x00" * 64)
    seen: list = []

    stt = STT(STTConfig(provider=STTProvider.DEEPGRAM))

    async def _spy(audio_path, provider, language, **kwargs):
        seen.append(language)
        return STTResult(success=True, text="ok")

    monkeypatch.setattr(stt, "_transcribe_with_provider", _spy)
    await stt.transcribe(clip, language=pinned)
    return seen


async def test_a_language_name_reaches_the_provider_as_a_code(monkeypatch, tmp_path):
    assert await _lang_reaching_the_provider(monkeypatch, tmp_path, "Russian") == ["ru"]


async def test_a_code_still_passes_through(monkeypatch, tmp_path):
    assert await _lang_reaching_the_provider(monkeypatch, tmp_path, "ru") == ["ru"]


async def test_nothing_pinned_is_still_detect(monkeypatch, tmp_path):
    """The original bug must not come back through the conversion."""
    assert await _lang_reaching_the_provider(monkeypatch, tmp_path, None) == [""]
    assert await _lang_reaching_the_provider(monkeypatch, tmp_path, "auto") == [""]


async def test_an_explicit_empty_language_detects_over_a_configured_one(monkeypatch, tmp_path):
    """``language=""`` asks for detection; ``None`` is the one that means "use config"."""
    from navig_audio.voice.stt import STT, STTConfig, STTProvider, STTResult

    clip = tmp_path / "a.wav"
    clip.write_bytes(b"\x00" * 64)
    seen: list = []
    stt = STT(STTConfig(provider=STTProvider.DEEPGRAM, language="ru"))

    async def _spy(audio_path, provider, language, **kwargs):
        seen.append(language)
        return STTResult(success=True, text="ok")

    monkeypatch.setattr(stt, "_transcribe_with_provider", _spy)
    await stt.transcribe(clip, language="")
    await stt.transcribe(clip, language=None)
    assert seen == ["", "ru"]


async def test_an_unmappable_name_degrades_to_detect(monkeypatch, tmp_path):
    """Detection is what these providers do well; a refused pin is total failure."""
    assert await _lang_reaching_the_provider(monkeypatch, tmp_path, "Klingon") == [""]


# ── Scribe: an empty transcript is a failure, so the fallbacks still run ─────


async def test_an_empty_scribe_transcript_falls_through_to_the_fallback(monkeypatch, tmp_path):
    import sys
    import types

    from navig_audio.voice.stt import STT, STTConfig, STTProvider, STTResult

    class _Gen:
        def __init__(self, *a, **k): ...
        async def transcribe(self, *a, **k):
            return {"text": "  ", "words": []}
        async def close(self): ...

    fake = types.ModuleType("navig_generate.tools.audio_generation")
    fake.AudioGenerationConfig = lambda **k: None
    fake.AudioGenerator = _Gen
    monkeypatch.setitem(sys.modules, "navig_generate.tools.audio_generation", fake)

    clip = tmp_path / "a.wav"
    clip.write_bytes(b"\x00" * 64)
    stt = STT(STTConfig(provider=STTProvider.ELEVENLABS,
                        fallback_providers=[STTProvider.DEEPGRAM]))

    scribe = await stt._transcribe_elevenlabs(clip, "")
    assert scribe.success is False and scribe.text is None
    assert scribe.error == "Scribe returned an empty transcript"

    async def _deepgram(audio_path, language, **kwargs):
        return STTResult(success=True, text="fallback heard it")

    monkeypatch.setattr(stt, "_transcribe_deepgram", _deepgram)
    result = await stt.transcribe(clip)
    assert result.success and result.text == "fallback heard it"


# ── MiMo: the temp WAV of a failed conversion is removed ─────────────────────


async def _mimo_ogg_with(monkeypatch, tmp_path, run):
    import subprocess
    import tempfile

    from navig_audio.voice.stt import STT, STTConfig, STTProvider

    made: list = []
    real_mkstemp = tempfile.mkstemp

    def _mkstemp(*a, **k):
        fd, name = real_mkstemp(dir=tmp_path, suffix=".wav")
        made.append(name)
        return fd, name

    monkeypatch.setattr(tempfile, "mkstemp", _mkstemp)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(STT, "_resolve_api_key", staticmethod(lambda *a, **k: "sk-test"))
    clip = tmp_path / "voice.ogg"
    clip.write_bytes(b"OggSFAKE")
    stt = STT(STTConfig(provider=STTProvider.MIMO, fallback_providers=[]))
    result = await stt._transcribe_mimo(clip, "")
    return result, made


async def test_a_missing_ffmpeg_leaves_no_temp_wav(monkeypatch, tmp_path):
    def _missing(*a, **k):
        raise FileNotFoundError("ffmpeg")

    result, made = await _mimo_ogg_with(monkeypatch, tmp_path, _missing)
    assert not result.success and "ffmpeg" in (result.error or "")
    assert made and not any(__import__("os").path.exists(p) for p in made)


async def test_a_failed_conversion_leaves_no_temp_wav(monkeypatch, tmp_path):
    import subprocess

    def _fails(*a, **k):
        return subprocess.CompletedProcess(a, 1, b"", b"bad input")

    result, made = await _mimo_ogg_with(monkeypatch, tmp_path, _fails)
    assert not result.success and "conversion failed" in (result.error or "")
    assert made and not any(__import__("os").path.exists(p) for p in made)


def test_a_wedged_local_whisper_does_not_hold_asyncio_run(monkeypatch, tmp_path):
    """asyncio.run() joins the default executor, so a worker left there after the
    timeout kept the voice command running until Whisper came back."""
    import asyncio
    import sys
    import threading
    import time
    from types import SimpleNamespace

    from navig_audio.voice import stt as stt_mod
    from navig_audio.voice.stt import STT, STTConfig, STTProvider

    release = threading.Event()

    class _Model:
        def transcribe(self, *a, **k):
            release.wait(20)
            return {"text": "late"}

    monkeypatch.setattr(stt_mod, "_local_whisper_engine", lambda: "openai_whisper")
    monkeypatch.setitem(sys.modules, "whisper", SimpleNamespace(load_model=lambda *_: _Model()))
    stt = STT(STTConfig(provider=STTProvider.WHISPER_LOCAL, whisper_local_timeout_seconds=1))

    started = time.monotonic()
    try:
        result = asyncio.run(stt._transcribe_whisper_local(tmp_path / "a.wav", ""))
        elapsed = time.monotonic() - started
    finally:
        release.set()

    assert not result.success and "timed out" in (result.error or "")
    assert elapsed < 10, f"asyncio.run waited {elapsed:.0f}s for the abandoned worker"
