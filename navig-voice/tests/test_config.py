"""Configuration resolution: the plugin namespace, env overrides, safe fallbacks."""

from __future__ import annotations

import navig_sdk.settings as sdk_settings
import pytest

from navig_voice.config import DEFAULT_PORT, VoiceConfig


@pytest.fixture
def settings_get(monkeypatch):
    """Stub ``navig_sdk.settings.get`` and record which plugin namespace was read."""
    seen: list[tuple[str, str]] = []

    def fake_get(plugin: str, key: str, default=None):
        seen.append((plugin, key))
        values = {
            "language": "fr",
            "server.port": "9123",
            "server.token": "s3cret",
            "navig_bin": "navig-dev",
        }
        return values.get(key, default)

    monkeypatch.setattr(sdk_settings, "get", fake_get)
    return seen


def test_load_reads_only_the_plugin_namespace(settings_get):
    loaded = VoiceConfig.load()
    assert loaded.language == "fr"
    assert loaded.port == 9123
    assert loaded.navig_bin == "navig-dev"
    assert loaded.auth_token == "s3cret"
    assert settings_get
    assert {plugin for plugin, _key in settings_get} == {"voice"}


def test_env_overrides_the_config(settings_get, monkeypatch):
    monkeypatch.setenv("NAVIG_VOICE_LANGUAGE", "ru")
    monkeypatch.setenv("NAVIG_VOICE_PORT", "9999")
    loaded = VoiceConfig.load()
    assert loaded.language == "ru"
    assert loaded.port == 9999


def test_unknown_language_falls_back_to_auto(monkeypatch):
    monkeypatch.setattr(sdk_settings, "get", lambda plugin, key, default=None: "de")
    assert VoiceConfig.load().language == "auto"


def test_invalid_port_falls_back_to_the_default(monkeypatch):
    monkeypatch.setattr(sdk_settings, "get", lambda plugin, key, default=None: "not-a-port")
    assert VoiceConfig.load().port == DEFAULT_PORT


def test_broken_config_reads_defaults(monkeypatch):
    def broken(plugin, key, default=None):
        raise RuntimeError("config manager is broken")

    monkeypatch.setattr(sdk_settings, "get", broken)
    loaded = VoiceConfig.load()
    assert loaded.language == "auto"
    assert loaded.host == "127.0.0.1"
    assert loaded.model == "navig-voice"


def test_public_dict_never_contains_the_token():
    public = VoiceConfig(auth_token="s3cret").public_dict()
    assert public["auth_required"] is True
    assert "s3cret" not in str(public)
    assert "auth_token" not in public


def test_with_overrides_replaces_one_field():
    base = VoiceConfig()
    changed = base.with_overrides(language="ru")
    assert changed.language == "ru"
    assert base.language == "auto"


def test_default_port_matches_the_documented_one():
    assert VoiceConfig().port == 8792
