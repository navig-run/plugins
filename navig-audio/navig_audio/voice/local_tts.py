"""Offline neural speech — sherpa-onnx reading an installed Piper pack. Never a network call.

The engine is loaded lazily on first synthesis (``sherpa_onnx`` is an optional extra,
``navig-audio[local-tts]``, and importing it costs real time), cached per pack, and fed
only from disk: model, tokens and the pack's own espeak-ng phonemiser data all live
under ``<config>/voice/packs/<name>/``. Under the ``offline`` voice policy this is the
only synthesizer that may run, which is why nothing here downloads — a missing piece is
an error with an install hint, never a silent fetch.

Output contract: **mono 16-bit PCM WAV bytes** plus the sample rate and the pack that
spoke. WAV needs no encoder binary (mp3 would need ffmpeg at synth time), and every
consumer of :meth:`navig_audio.voice.tts.TTS.synthesize` learns the real format from
``TTSResult.format`` — the deck route sets its ``Content-Type`` from that field, so the
header never lies about the bytes.
"""

from __future__ import annotations

import importlib.util
import io
import threading
import wave
from pathlib import Path
from typing import Any

from navig_audio.voice import packs as _packs

#: Engine build parameters. CPU-only by design (no CUDA import, no GPU requirement).
NUM_THREADS = 1
_PROVIDER = "cpu"

_ENGINES: dict[str, Any] = {}
_ENGINE_LOCK = threading.Lock()


class LocalTTSError(RuntimeError):
    """The on-device engine cannot speak right now — the message says what to do."""


def sherpa_available() -> bool:
    """Is the optional sherpa-onnx extra importable? (find_spec — never imports it.)"""
    try:
        return importlib.util.find_spec("sherpa_onnx") is not None
    except (ImportError, ValueError):
        return False


def readiness() -> tuple[bool, str]:
    """``(can_speak, why_not)`` — the catalog's own LOCAL row, single-sourced.

    Distinguishes the two unavailable states honestly: the ``sherpa-onnx`` extra not
    installed, vs the extra present but no voice pack on disk.
    """
    from navig_audio.voice.catalog import TTSProvider, provider_status  # noqa: PLC0415

    row = provider_status(TTSProvider.LOCAL)
    return bool(row["available"]), str(row.get("unavailable_reason") or "")


def pick_pack(voice: str | None = None, lang: str | None = None) -> Path:
    """The pack to speak with: an installed ``voice`` id, else the ``lang``, else a default.

    The default prefers English, then the first installed pack — an explicit caller that
    names nothing gets the widest-coverage voice rather than a language guess by list
    order.
    """
    installed = _packs.installed_packs()
    if not installed:
        ok, why = readiness()
        raise LocalTTSError(why if not ok else "no voice pack installed")
    if voice:
        for p in installed:
            if voice in (p.name, p.voice_id):
                return _packs.pack_dir(p.name)
        here = ", ".join(p.name for p in installed)
        raise LocalTTSError(f"{voice!r} is not an installed local voice (installed: {here})")
    if lang:
        for p in installed:
            if p.lang == lang:
                return _packs.pack_dir(p.name)
        # A missing language is not fatal: fall through to the default pack, and the
        # caller hears the substitution (the deck says so in X-Navig-Voice-Id).
    for p in installed:
        if p.lang == "en":
            return _packs.pack_dir(p.name)
    return _packs.pack_dir(installed[0].name)


def _engine_for(pack: Path) -> Any:
    """Build (once) and cache the sherpa-onnx engine for this pack directory."""
    key = str(pack)
    engine = _ENGINES.get(key)
    if engine is not None:
        return engine
    if not sherpa_available():
        raise LocalTTSError("sherpa-onnx is not installed — pip install 'navig-audio[local-tts]'")
    models = sorted(pack.glob("*.onnx"))
    tokens = pack / "tokens.txt"
    data_dir = _packs.espeak_data_dir(pack)
    if not models:
        raise LocalTTSError(f"pack {pack.name} has no .onnx model — reinstall it")
    if not tokens.is_file():
        raise LocalTTSError(f"pack {pack.name} has no tokens.txt — reinstall it")
    if not data_dir.is_dir():
        raise LocalTTSError(
            f"pack {pack.name} has no phonemiser data — reinstall it "
            f"(navig voice packs install {pack.name})"
        )
    import sherpa_onnx  # lazy: optional extra, and slow to import

    cfg = sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(
            vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                model=str(models[0]),
                tokens=str(tokens),
                data_dir=str(data_dir),
            ),
            num_threads=NUM_THREADS,
            provider=_PROVIDER,
        ),
    )
    with _ENGINE_LOCK:
        engine = _ENGINES.get(key)
        if engine is None:
            try:
                engine = sherpa_onnx.OfflineTts(cfg)
            except Exception as exc:  # noqa: BLE001 — a native load failure must be a clean error
                raise LocalTTSError(f"could not load pack {pack.name}: {exc}") from exc
            _ENGINES[key] = engine
    return engine


def _to_wav(samples: Any, sample_rate: int) -> bytes:
    """float32 samples → mono 16-bit PCM WAV bytes (clipped, little-endian)."""
    import numpy as np

    arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    np.clip(arr, -1.0, 1.0, out=arr)
    pcm = (arr * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sample_rate))
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def _detect(text: str) -> str | None:
    """The language the text is written in — consulted only when the caller named none.

    Without this a French line took the English pack (``pick_pack``'s documented
    no-information default) and was mispronounced; detection returns ``None`` when it
    honestly cannot tell, and the default then applies exactly as before.
    """
    try:
        from navig_audio.reader import detect_language  # noqa: PLC0415 — lazy: reader is the heavier module

        return detect_language(text)
    except Exception:  # noqa: BLE001 — a detection failure must never break synthesis
        return None


def synthesize(text: str, *, voice: str | None = None, lang: str | None = None) -> tuple[bytes, int, str]:
    """Speak ``text`` on-device: ``(wav_bytes, sample_rate, pack_name)``.

    Raises :class:`LocalTTSError` when the engine or the pack is unavailable — every
    failure is local state, never a network problem.
    """
    ok, why = readiness()
    if not ok:
        raise LocalTTSError(why)
    if lang is None:
        lang = _detect(text)
    pack = pick_pack(voice, lang)
    engine = _engine_for(pack)
    try:
        audio = engine.generate(text, sid=0, speed=1.0)
    except Exception as exc:  # noqa: BLE001 — native errors become one clean message
        raise LocalTTSError(f"{pack.name} failed to synthesize: {exc}") from exc
    samples = getattr(audio, "samples", None)
    rate = int(getattr(audio, "sample_rate", 0) or 0)
    if samples is None or len(samples) == 0 or rate <= 0:
        raise LocalTTSError(f"{pack.name} returned no audio")
    return _to_wav(samples, rate), rate, pack.name


def warm(voice: str | None = None, lang: str | None = None) -> bool:
    """Load the pack's engine now so the first real request is not the slow one.

    Returns False when there is nothing local to warm (extra or packs missing) —
    the caller reports that instead of pretending.
    """
    try:
        pack = pick_pack(voice, lang)
        _engine_for(pack)
    except LocalTTSError:
        return False
    return True


def unload() -> None:
    """Drop cached engines (tests, and after a pack is removed)."""
    with _ENGINE_LOCK:
        _ENGINES.clear()
