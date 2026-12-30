"""`navig voice usage | policy | budget` and `speak --profile`."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_audio.commands import voice as cmd
from navig_audio.voice import usage

runner = CliRunner()


class _CM:
    def __init__(self):
        self.data: dict = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set_global(self, key, value):
        self.data[key] = value


@pytest.fixture
def cm(monkeypatch, tmp_path):
    fake = _CM()
    monkeypatch.setattr(cmd, "_cm", lambda: fake)
    monkeypatch.setattr(usage, "ledger_path", lambda: tmp_path / "voice" / "usage.json")
    monkeypatch.setenv("COLUMNS", "120")
    return fake


def test_policy_shows_and_sets(cm):
    res = runner.invoke(cmd.voice_app, ["policy"])
    assert res.exit_code == 0 and "auto" in res.output
    res = runner.invoke(cmd.voice_app, ["policy", "free", "--paid-fallback"])
    assert res.exit_code == 0
    assert cm.data == {"voice.policy": "free", "voice.paid_fallback": True}
    res = runner.invoke(cmd.voice_app, ["policy", "loud"])
    assert res.exit_code == 2 and "voice.policy" not in {k for k, v in cm.data.items() if v == "loud"}


def test_budget_sets_and_zero_means_off(cm):
    res = runner.invoke(cmd.voice_app, ["budget", "0"])
    assert res.exit_code == 0 and "off" in res.output
    assert cm.data["voice.daily_char_budget"] == 0
    res = runner.invoke(cmd.voice_app, ["budget", "5000"])
    assert "5,000" in res.output


def test_usage_lists_paid_days_and_json(cm):
    usage.record("elevenlabs", 1200, usd=0.096)
    res = runner.invoke(cmd.voice_app, ["usage"])
    assert res.exit_code == 0 and "1,200" in res.output and "elevenlabs" in res.output
    res = runner.invoke(cmd.voice_app, ["usage", "--json"])
    data = json.loads(res.output)
    assert data["paid_chars_today"] == 1200 and data["policy"] == "auto"


def test_speak_with_an_unknown_profile_fails_cleanly(monkeypatch):
    from navig.presets import catalog

    monkeypatch.setattr(catalog, "get_preset", lambda pid: None)
    res = runner.invoke(cmd.voice_app, ["speak", "hi", "--profile", "speech/nope", "--no-play"])
    assert res.exit_code == 2 and "no voice profile" in res.output


def test_speak_with_a_profile_uses_its_settings(monkeypatch, tmp_path):
    from navig.presets import catalog

    from navig_audio.voice.tts import TTS, TTSResult

    class _P:
        name, tool = "Deep RU", "speech"
        params = {"provider": "edge", "voice": "ru-RU-DmitryNeural", "lang": "ru", "pitch_hz": -6, "pronounce": ["NAVIG=Навиг"]}

    monkeypatch.setattr(catalog, "get_preset", lambda pid: _P())
    seen = {}

    async def fake(self, text, provider=None, voice=None, output_path=None, **kw):
        seen.update(text=text, provider=provider, voice=voice, pitch=self.config.pitch, **kw)
        out = tmp_path / "o.mp3"
        out.write_bytes(b"ID3")
        return TTSResult(success=True, audio_path=out, provider=provider, voice=voice)

    monkeypatch.setattr(TTS, "synthesize", fake)
    # The profile test runs under whatever policy the operator's config holds — the new
    # offline gate in `speak` reads it, so pin the default here; offline itself is
    # covered by the two tests below.
    monkeypatch.setattr(cmd, "_policy_or_none", lambda: "auto")
    res = runner.invoke(cmd.voice_app, ["speak", "Это NAVIG", "--profile", "speech/x", "--no-play"])
    assert res.exit_code == 0, res.output
    assert seen["text"] == "Это Навиг" and seen["voice"] == "ru-RU-DmitryNeural"
    assert seen["pitch"] == "-6Hz" and seen["lang"] == "ru"


# ── the offline policy gate inside `speak` ────────────────────────────────────


def _seed_local_pack(tmp_path):
    """A minimal installed pack so LOCAL availability can be on inside a test."""
    import hashlib
    import json
    from pathlib import Path as _P

    from navig_audio.voice import packs as pk

    name = "en_US-ljspeech-medium"
    root = tmp_path / "packs"
    d = root / name
    (d / "espeak-ng-data").mkdir(parents=True, exist_ok=True)
    (d / "espeak-ng-data" / "phontab").write_text("x", encoding="utf-8")
    (d / f"{name}.onnx").write_bytes(b"O")
    (d / "tokens.txt").write_text("a 1\n", encoding="utf-8")
    (d / "MODEL_CARD").write_text("c")

    def entry(p: _P) -> dict:
        return {"name": p.name, "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                "bytes": p.stat().st_size}

    spec = pk.get_pack(name)
    (d / "manifest.json").write_text(json.dumps({
        "name": name, "lang": "en", "voice_id": name, "engine": "piper",
        "url": spec.url, "sha256": spec.sha256, "bytes": spec.bytes,
        "license": spec.license, "license_url": spec.license_url, "source": spec.source,
        "sample_rate": spec.sample_rate,
        "files": [
            entry(d / f"{name}.onnx"), entry(d / "tokens.txt"), entry(d / "MODEL_CARD"),
            {"name": "espeak-ng-data", "kind": "tree", "files": 1, "bytes": 1, "sha256": "t"},
        ],
        "installed_at": "2026-10-18T00:00:00+00:00",
    }), encoding="utf-8")
    return root


def test_speak_under_offline_never_reaches_a_cloud_engine(cm, monkeypatch, tmp_path):
    from navig_audio.voice import packs as pk
    from navig_audio.voice.tts import TTS

    cm.data["voice.policy"] = "offline"
    # hermetic: no packs installed here, whatever the operator's machine holds
    monkeypatch.setattr(pk, "packs_root", lambda: tmp_path / "packs")
    called: list = []

    async def fake(self, text, provider=None, voice=None, output_path=None, **kw):
        called.append(provider)
        raise AssertionError("the engine must not be reached under offline refusal")

    monkeypatch.setattr(TTS, "synthesize", fake)

    res = runner.invoke(cmd.voice_app, ["speak", "private note", "--no-play"])
    assert res.exit_code == 2, res.output
    assert "Offline" in res.output
    # the refusal says what is missing, not just "no"
    assert "voice packs" in res.output or "sherpa-onnx" in res.output
    assert called == [], "text reached the engine while offline had no on-device voice"

    res = runner.invoke(cmd.voice_app, ["speak", "hi", "-p", "edge", "--no-play"])
    assert res.exit_code == 2 and "online service" in res.output
    assert called == []


def test_speak_under_offline_speaks_with_the_on_device_engine(cm, monkeypatch, tmp_path):
    from navig_audio.voice import catalog as cat
    from navig_audio.voice import packs as pk
    from navig_audio.voice.tts import TTS, TTSProvider, TTSResult

    cm.data["voice.policy"] = "offline"
    _seed_local_pack(tmp_path)
    monkeypatch.setattr(pk, "packs_root", lambda: tmp_path / "packs")
    monkeypatch.setattr(cat, "_installed", lambda module: True)  # the extra is present
    seen: dict = {}

    async def fake(self, text, provider=None, voice=None, output_path=None, **kw):
        seen.update(provider=provider, voice=voice, lang=kw.get("lang"))
        out = tmp_path / "clip.wav"
        out.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
        return TTSResult(success=True, audio_path=out, provider=provider, voice=voice,
                         format="wav", sample_rate=22050)

    monkeypatch.setattr(TTS, "synthesize", fake)
    res = runner.invoke(cmd.voice_app, ["speak", "Hello offline.", "--no-play"])
    assert res.exit_code == 0, res.output
    assert seen["provider"] is TTSProvider.LOCAL
    # the PACK is chosen inside the engine (pick_pack rules are pinned in test_local_tts);
    # the CLI's job here is that the offline request never names a cloud provider.
    assert seen["voice"] in (None, "en_US-ljspeech-medium")
