"""The speech capability catalog: honest availability, cost class, and Auto's free-only rule."""

from __future__ import annotations

import hashlib
import json

import pytest

from navig_audio.voice import catalog as cat
from navig_audio.voice.tts import TTS, TTSProvider


@pytest.fixture
def keys(monkeypatch):
    found: dict[str, str] = {}
    monkeypatch.setattr(cat, "_installed", lambda module: True)
    monkeypatch.setattr(TTS, "_resolve_api_key", staticmethod(lambda provider, *env: found.get(provider)))
    return found


def test_every_engine_provider_has_a_catalog_row():
    # A provider added to the engine without a catalog row would be invisible to every
    # client (and pick_provider would KeyError on it).
    assert set(cat._SPECS) == set(TTSProvider)


def test_auto_only_lists_free_engines():
    for prov in cat.AUTO_ORDER:
        assert cat._SPECS[prov].cost_class == cat.FREE


def test_auto_never_picks_a_paid_engine_even_when_keyed(keys):
    keys.update({"elevenlabs": "k", "openai": "k", "mimo": "k"})
    assert cat.pick_provider(None) is TTSProvider.EDGE


def test_named_provider_needs_its_key(keys):
    with pytest.raises(cat.RoutingError, match="API key"):
        cat.pick_provider(TTSProvider.ELEVENLABS)
    keys["elevenlabs"] = "k"
    assert cat.pick_provider(TTSProvider.ELEVENLABS) is TTSProvider.ELEVENLABS


def test_parse_provider():
    assert cat.parse_provider(None) is None
    assert cat.parse_provider("AUTO") is None
    assert cat.parse_provider(" edge ") is TTSProvider.EDGE
    with pytest.raises(cat.RoutingError, match="unknown provider"):
        cat.parse_provider("piper")


def test_core_languages_have_edge_voices():
    for lang in cat.CORE_LANGUAGES:
        assert cat.default_voice(TTSProvider.EDGE, lang).startswith(
            {"fr": "fr-FR", "ru": "ru-RU", "en": "en-"}[lang]
        )


def test_edge_voice_shape_check():
    assert cat.known_voice(TTSProvider.EDGE, "de-DE-KatjaNeural")
    assert not cat.known_voice(TTSProvider.EDGE, "Katja")
    assert not cat.known_voice(TTSProvider.EDGE, "")
    assert cat.known_voice(TTSProvider.ELEVENLABS, "anyClonedVoiceId")


# ── offline: the on-device engine and the never-leak guarantee ────────────────


@pytest.fixture
def local_env(monkeypatch, tmp_path):
    """Control LOCAL's two availability facts: the sherpa extra, and an installed pack.

    The packs root is isolated (never the operator's config dir) and starts empty.
    """
    from navig_audio.voice import packs as pk

    root = tmp_path / "packs"
    monkeypatch.setattr(pk, "packs_root", lambda: root)
    sherpa = {"on": False}
    packs_on = {"on": False}

    def _installed(module):
        if module == "sherpa_onnx":
            return sherpa["on"]
        return True

    monkeypatch.setattr(cat, "_installed", _installed)
    original = pk.installed_packs

    def _installed_packs(*, root=None):
        return original(root=root) if packs_on["on"] else []

    monkeypatch.setattr(pk, "installed_packs", _installed_packs)

    def seed(name="en_US-ljspeech-medium"):
        packs_on["on"] = True
        d = root / name
        (d / "espeak-ng-data").mkdir(parents=True, exist_ok=True)
        (d / "espeak-ng-data" / "phontab").write_text("x", encoding="utf-8")
        (d / f"{name}.onnx").write_bytes(b"O")
        (d / "tokens.txt").write_text("a 1\n", encoding="utf-8")
        (d / "MODEL_CARD").write_text("c")
        spec = pk.get_pack(name)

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

    return {"sherpa": sherpa, "packs": packs_on, "seed": seed, "root": root}


def test_local_availability_distinguishes_its_two_states(local_env):
    # 1. extra missing, no packs → the EXTRA is the named gap
    row = cat.provider_status(TTSProvider.LOCAL)
    assert row["available"] is False
    assert "sherpa-onnx is not installed" in row["unavailable_reason"]
    assert row["sherpa_installed"] is False and row["packs"] == []
    # 2. extra present, no packs → the PACK is the named gap (a different sentence)
    local_env["sherpa"]["on"] = True
    row = cat.provider_status(TTSProvider.LOCAL)
    assert row["available"] is False
    assert "no voice pack installed" in row["unavailable_reason"]
    assert row["sherpa_installed"] is True
    # 3. both present → available, voices = the installed packs
    local_env["seed"]()
    row = cat.provider_status(TTSProvider.LOCAL)
    assert row["available"] is True and row["unavailable_reason"] == ""
    assert [v["id"] for v in row["voices"]] == ["en_US-ljspeech-medium"]
    assert row["sends_text_external"] is False


def test_offline_resolves_only_to_local_or_refuses(local_env):
    for req in (None, TTSProvider.LOCAL):
        with pytest.raises(cat.RoutingError, match="Offline"):
            cat.route(req, "offline")  # nothing installed yet

    local_env["sherpa"]["on"] = True
    local_env["seed"]()
    for req in (None, TTSProvider.LOCAL):
        r = cat.route(req, "offline")
        assert r.provider is TTSProvider.LOCAL and r.paid is False


def test_offline_never_routes_to_a_network_provider(local_env):
    """The §4 regression: under offline, no combination may return a provider that
    sends text out — not the default, not a named one, not with everything keyed."""
    local_env["sherpa"]["on"] = True
    cloud = [p for p in TTSProvider if p is not TTSProvider.LOCAL]
    # with and without a pack installed, with every cloud key "present"
    for seeded in (False, True):
        if seeded:
            local_env["seed"]()
        for req in [None, *cloud]:
            try:
                r = cat.route(req, "offline")
            except cat.RoutingError:
                continue
            assert r.provider is TTSProvider.LOCAL, (seeded, req, r.provider)
            assert cat.provider_status(r.provider)["sends_text_external"] is False


def test_auto_and_free_never_pick_local_even_when_it_is_available(local_env):
    local_env["sherpa"]["on"] = True
    local_env["seed"]()
    assert cat.route(None, "auto").provider is TTSProvider.EDGE
    assert cat.route(None, "free").provider is TTSProvider.EDGE
    # naming it explicitly is the opt-in — allowed under auto/free, never implicit
    assert cat.route(TTSProvider.LOCAL, "auto").provider is TTSProvider.LOCAL
    assert cat.route(TTSProvider.LOCAL, "free").provider is TTSProvider.LOCAL
    # and a cloud provider stays refused under free even with local available
    with pytest.raises(cat.RoutingError, match="Free mode"):
        cat.route(TTSProvider.ELEVENLABS, "free")


def test_offline_refusal_with_local_unavailable_names_the_missing_piece(local_env):
    with pytest.raises(cat.RoutingError, match="sherpa-onnx is not installed"):
        cat.route(None, "offline")
    local_env["sherpa"]["on"] = True
    with pytest.raises(cat.RoutingError, match="no voice pack installed"):
        cat.route(None, "offline")
    # a named cloud provider under offline is refused as online, not as missing-local
    with pytest.raises(cat.RoutingError, match="online service"):
        cat.route(TTSProvider.EDGE, "offline")


def test_local_voice_selection_follows_installed_packs(local_env):
    assert cat.default_voice(TTSProvider.LOCAL, "en") is None  # nothing installed
    local_env["seed"]()  # en pack
    assert cat.default_voice(TTSProvider.LOCAL, "fr") == "en_US-ljspeech-medium"  # falls back
    assert cat.default_voice(TTSProvider.LOCAL, "en") == "en_US-ljspeech-medium"
    assert cat.known_voice(TTSProvider.LOCAL, "en_US-ljspeech-medium") is True
    assert cat.known_voice(TTSProvider.LOCAL, "fr_FR-siwis-medium") is False  # not installed
    assert cat.known_voice(TTSProvider.LOCAL, "") is False


def test_auto_order_and_paid_fallback_never_gain_local(local_env):
    local_env["sherpa"]["on"] = True
    local_env["seed"]()
    assert TTSProvider.LOCAL not in cat.AUTO_ORDER
    assert TTSProvider.LOCAL not in cat.PREMIUM_ORDER
    assert cat.voice_catalog()["auto_order"] == ["edge"]
