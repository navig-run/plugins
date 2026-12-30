"""The on-device engine: lazy sherpa import, pack selection, WAV contract, no cloud fallback.

Runs WITHOUT sherpa-onnx (a blocking meta-path finder makes "missing" deterministic even
on a machine that has it) and WITHOUT the network. The TTS-level tests pin the two
behaviours every consumer depends on:

* a failed local synthesis ends the fallback chain — a network provider is never the
  next try behind the on-device engine (the offline policy's guarantee inside the engine);
* the local cache lives in ``.wav`` next to the cloud ``.mp3`` cache, so neither can
  ever be served under the other's name.
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
import wave
from pathlib import Path

import pytest

from navig_audio.voice import local_tts, packs
from navig_audio.voice.tts import TTS, TTSConfig, TTSProvider, TTSResult


class _BlockSherpa:
    """A meta-path finder that makes ``import sherpa_onnx`` fail deterministically.

    Inserted at the FRONT of ``sys.meta_path``, so this holds even on a machine where
    the real extra is installed — the missing-extra path is tested, not assumed.
    """

    def find_spec(self, name, path=None, target=None):
        if name == "sherpa_onnx" or name.startswith("sherpa_onnx."):
            raise ImportError("sherpa_onnx blocked for this test")
        return None


@pytest.fixture
def no_sherpa(monkeypatch):
    monkeypatch.setattr(sys, "meta_path", [_BlockSherpa(), *sys.meta_path])
    return True


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "packs"
    monkeypatch.setattr(packs, "packs_root", lambda: r)
    return r


def _seed(root: Path, name: str) -> Path:
    d = root / name
    (d / "espeak-ng-data").mkdir(parents=True)
    (d / "espeak-ng-data" / "phontab").write_text("x", encoding="utf-8")
    (d / f"{name}.onnx").write_bytes(b"O")
    (d / "tokens.txt").write_text("a 1\n", encoding="utf-8")
    (d / "MODEL_CARD").write_text("c")
    spec = packs.get_pack(name)

    def entry(fname: str) -> dict:  # sizes from the real files — is_installed checks them
        p = d / fname
        return {"name": fname, "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                "bytes": p.stat().st_size}

    (d / "manifest.json").write_text(json.dumps({
        "name": name, "lang": spec.lang, "voice_id": name, "engine": spec.engine,
        "url": spec.url, "sha256": spec.sha256, "bytes": spec.bytes,
        "license": spec.license, "license_url": spec.license_url, "source": spec.source,
        "sample_rate": spec.sample_rate,
        "files": [
            entry(f"{name}.onnx"), entry("tokens.txt"), entry("MODEL_CARD"),
            {"name": "espeak-ng-data", "kind": "tree", "files": 1, "bytes": 1, "sha256": "t"},
        ],
        "installed_at": "2026-10-18T00:00:00+00:00",
    }), encoding="utf-8")
    return d


# ── availability: the two states, without sherpa installed ────────────────────


def test_missing_extra_is_reported_with_the_install_command(no_sherpa, root):
    """The import-failure path, proven with a blocking finder — no sherpa needed."""
    assert local_tts.sherpa_available() is False
    ok, why = local_tts.readiness()
    assert ok is False
    assert "sherpa-onnx is not installed" in why and "local-tts" in why
    with pytest.raises(local_tts.LocalTTSError, match="local-tts"):
        local_tts.synthesize("hi", voice="en_US-ljspeech-medium")


def test_no_pack_is_a_different_error_than_no_extra(root, monkeypatch):
    from navig_audio.voice import catalog as cat

    monkeypatch.setattr(local_tts, "sherpa_available", lambda: True)
    monkeypatch.setattr(cat, "_installed", lambda module: True)  # extra present
    ok, why = local_tts.readiness()
    assert ok is False and "no voice pack installed" in why and "voice packs install" in why
    assert "sherpa-onnx is not installed" not in why  # the two states never share a sentence

    _seed(root, "en_US-ljspeech-medium")
    ok, why = local_tts.readiness()
    assert ok is True and why == ""


def test_pick_pack_selection_rules(root):
    _seed(root, "en_US-ljspeech-medium")
    _seed(root, "fr_FR-siwis-medium")

    assert local_tts.pick_pack(None, None) == root / "en_US-ljspeech-medium"  # default: en
    assert local_tts.pick_pack(None, "fr") == root / "fr_FR-siwis-medium"
    assert local_tts.pick_pack("fr_FR-siwis-medium", "en") == root / "fr_FR-siwis-medium"
    # an unknown language falls back to the default pack; an unknown VOICE is an error
    assert local_tts.pick_pack(None, "de") == root / "en_US-ljspeech-medium"
    with pytest.raises(local_tts.LocalTTSError, match="not an installed local voice"):
        local_tts.pick_pack("xx_NoPack-medium", None)


def test_pick_pack_with_nothing_installed_says_what_to_install(root, monkeypatch):
    from navig_audio.voice import catalog as cat

    monkeypatch.setattr(cat, "_installed", lambda module: True)  # extra present → the PACK is the gap
    with pytest.raises(local_tts.LocalTTSError, match="voice packs install"):
        local_tts.pick_pack(None, "en")


# ── synthesis: WAV bytes, engine cache ────────────────────────────────────────


class _FakeAudio:
    def __init__(self, n, sr=22050):
        self.samples = [0.25] * n
        self.sample_rate = sr


class _FakeEngine:
    def __init__(self):
        self.calls: list[str] = []

    def generate(self, text, sid=0, speed=1.0):
        self.calls.append(text)
        return _FakeAudio(n=2205)  # 0.1 s at 22050


def test_synthesize_returns_wav_with_honest_headers(root, monkeypatch):
    from navig_audio.voice import catalog as cat

    _seed(root, "fr_FR-siwis-medium")
    monkeypatch.setattr(cat, "_installed", lambda module: True)  # the extra is present
    engine = _FakeEngine()
    monkeypatch.setattr(local_tts, "_engine_for", lambda pack: engine)

    data, sr, name = local_tts.synthesize("Bonjour.", lang="fr")
    assert name == "fr_FR-siwis-medium" and sr == 22050
    assert data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    with wave.open(io.BytesIO(data)) as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2
        assert w.getframerate() == 22050
        assert w.getnframes() == 2205  # one sample per engine sample, nothing resampled
    assert engine.calls == ["Bonjour."]
    # the engine was built for THIS pack (model + tokens + its own phonemiser)
    # and cached: a second call reuses it (monkeypatched here, cached in warm()).


def test_warm_reports_false_when_there_is_nothing_local(root):
    assert local_tts.warm() is False  # no extra / no pack — never raises


# ── TTS-level: the fallback guard and the cache format ────────────────────────


def test_a_failed_local_synthesis_never_falls_back_to_a_network_provider(tmp_path, monkeypatch):
    """Regression: TTSConfig's default fallback chain ends in Edge — if local failed and
    the chain continued, offline text would leave the machine through the back door."""
    attempted: list = []

    async def fake_dispatch(text, provider, voice, output_path, **kw):
        attempted.append(provider)
        return TTSResult(success=False, error="no voice pack installed — install one")

    engine = TTS(TTSConfig(provider=TTSProvider.LOCAL, fallback_providers=[TTSProvider.EDGE],
                           cache_dir=tmp_path))
    engine._synthesize_with_provider = fake_dispatch  # type: ignore[method-assign]

    import asyncio

    result = asyncio.run(engine.synthesize("secret note"))
    assert attempted == [TTSProvider.LOCAL], "the chain continued to a network provider!"
    assert result.success is False
    assert "no voice pack installed" in (result.error or "")


def test_local_results_cache_as_wav_and_cloud_as_mp3(tmp_path, monkeypatch):
    calls: list = []

    async def fake_dispatch(text, provider, voice, output_path, **kw):
        calls.append(provider)
        assert output_path is not None
        payload = b"RIFF-bytes" if provider == TTSProvider.LOCAL else b"ID3-bytes"
        output_path.write_bytes(payload)
        return TTSResult(success=True, audio_path=output_path, provider=provider,
                         voice=voice or "pack", format="wav" if provider == TTSProvider.LOCAL else "mp3")

    def engine(provider):
        e = TTS(TTSConfig(provider=provider, fallback_providers=[], cache_dir=tmp_path))
        e._synthesize_with_provider = fake_dispatch  # type: ignore[method-assign]
        return e

    local = engine(TTSProvider.LOCAL)
    cloud = engine(TTSProvider.EDGE)

    import asyncio

    asyncio.run(local.synthesize("hello local", provider=TTSProvider.LOCAL))
    asyncio.run(cloud.synthesize("hello cloud", provider=TTSProvider.EDGE))
    wav_files = sorted(tmp_path.glob("*.wav"))
    mp3_files = sorted(tmp_path.glob("*.mp3"))
    assert len(wav_files) == 1 and len(mp3_files) == 1, (wav_files, mp3_files)
    assert wav_files[0].read_bytes() == b"RIFF-bytes"
    assert mp3_files[0].read_bytes() == b"ID3-bytes"

    # second pass: each provider is served from ITS format's file, no re-synthesis
    asyncio.run(local.synthesize("hello local", provider=TTSProvider.LOCAL))
    asyncio.run(cloud.synthesize("hello cloud", provider=TTSProvider.EDGE))
    assert len(calls) == 2, "a warm cache entry was not used"

    # and cached_clip names the right file for each provider
    assert local.cached_clip("hello local", TTSProvider.LOCAL) == wav_files[0]
    assert cloud.cached_clip("hello cloud", TTSProvider.EDGE) == mp3_files[0]


def test_local_engine_errors_surface_with_the_install_hint(tmp_path, monkeypatch):
    def _boom(text, *, voice=None, lang=None):
        raise local_tts.LocalTTSError("sherpa-onnx is not installed — pip install 'navig-audio[local-tts]'")

    monkeypatch.setattr(local_tts, "synthesize", _boom)
    e = TTS(TTSConfig(provider=TTSProvider.LOCAL, fallback_providers=[], cache_dir=tmp_path))
    import asyncio

    result = asyncio.run(e.synthesize("hi", provider=TTSProvider.LOCAL))
    assert result.success is False
    assert "local-tts" in (result.error or "")
    assert not list(tmp_path.glob("*")), "a failed synthesis must not leave audio behind"


def test_list_voices_for_local_shows_only_installed_packs(root):
    _seed(root, "ru_RU-denis-medium")

    import asyncio

    voices = asyncio.run(TTS(TTSConfig()).list_voices(TTSProvider.LOCAL))
    assert [v["id"] for v in voices] == ["ru_RU-denis-medium"]
    assert voices[0]["language"] == "ru"


def test_a_lang_less_call_detects_the_text_and_an_explicit_lang_still_wins(root, monkeypatch):
    """Regression: with lang=None every caller (CLI without --lang, any API call that
    omits lang) took the English pack for French or Russian text. The engine now detects
    what the caller did not say; an explicit lang or voice keeps precedence, and a
    detection failure falls back to the documented default instead of raising."""
    from navig_audio.voice import catalog as cat

    _seed(root, "en_US-ljspeech-medium")
    _seed(root, "fr_FR-siwis-medium")
    monkeypatch.setattr(cat, "_installed", lambda module: True)  # the extra is present
    engine = _FakeEngine()
    monkeypatch.setattr(local_tts, "_engine_for", lambda pack: engine)

    fr_text = "Le café est très joli et la façade est déjà peinte pour vous."
    _, _, name = local_tts.synthesize(fr_text)
    assert name == "fr_FR-siwis-medium", f"language detection chose {name!r} for French text"

    en_text = "The quick brown fox is the leader of the pack and that is that."
    _, _, name = local_tts.synthesize(en_text)
    assert name == "en_US-ljspeech-medium", f"detection chose {name!r} for English text"

    _, _, name = local_tts.synthesize(en_text, lang="fr")  # explicit lang beats the text
    assert name == "fr_FR-siwis-medium"

    # detection blowing up never breaks synthesis: the default pack answers instead
    monkeypatch.setitem(sys.modules, "navig_audio.reader", None)
    _, _, name = local_tts.synthesize(fr_text)
    assert name == "en_US-ljspeech-medium"
