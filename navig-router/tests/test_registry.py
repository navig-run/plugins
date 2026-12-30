"""Registry defaults, config layering, validation and URL shapes."""

from __future__ import annotations

import json

import pytest
from navig_router import config as config_mod
from navig_router.config import (
    ConfigError,
    Provider,
    load_registry,
    normalize_strategy,
)


def test_defaults_are_a_working_router():
    registry = load_registry()
    assert {"anthropic", "openai", "deepseek", "openrouter", "mimo", "ollama"} <= set(
        registry.providers)
    assert {"navig/fast", "navig/smart", "navig/local", "navig/mimo"} <= set(registry.aliases)
    assert registry.aliases["navig/fast"].primary == "deepseek/deepseek-chat"
    assert registry.aliases["navig/smart"].targets[0] == "anthropic/claude-sonnet-4-6"
    assert registry.settings.auth_enabled is True


def test_a_config_file_overlays_defaults(tmp_path):
    path = tmp_path / "router.json"
    path.write_text(json.dumps({
        "providers": {
            "alpha": {
                "base_url": "https://alpha.test/v1",
                "key": "vault:alpha",
                "models": {"fast": "alpha-fast-1"},
            }
        },
        "aliases": {
            "t/fast": {
                "model": "alpha/fast",
                "fallbacks": ["openai/gpt-4.1-mini"],
                "strategy": "cheapest",
                "description": "test chain",
            }
        },
        "settings": {"retries": 4, "timeout": 9},
    }), encoding="utf-8")
    registry = load_registry(path)
    assert registry.providers["alpha"].models["fast"] == "alpha-fast-1"
    assert registry.providers["alpha"].upstream_model("fast") == "alpha-fast-1"
    assert registry.aliases["t/fast"].targets == ("alpha/fast", "openai/gpt-4.1-mini")
    assert registry.aliases["t/fast"].strategy == "cheapest"
    assert registry.settings.retries == 4
    assert registry.settings.timeout == 9
    # Defaults survive a partial overlay.
    assert "anthropic" in registry.providers


def test_yaml_and_the_router_wrapper_are_accepted(tmp_path):
    pytest.importorskip("yaml")
    path = tmp_path / "router.yaml"
    path.write_text(
        "router:\n"
        "  settings:\n"
        "    retries: 3\n"
        "  aliases:\n"
        "    t/y: openai/gpt-5\n",
        encoding="utf-8",
    )
    registry = load_registry(path)
    assert registry.settings.retries == 3
    assert registry.aliases["t/y"].targets == ("openai/gpt-5",)


def test_alias_shorthand_string_and_list(tmp_path):
    path = tmp_path / "router.json"
    path.write_text(json.dumps({
        "aliases": {
            "t/one": "openai/gpt-5",
            "t/two": ["openai/gpt-5", "openai/gpt-4.1-mini"],
        }
    }), encoding="utf-8")
    registry = load_registry(path)
    assert registry.aliases["t/one"].targets == ("openai/gpt-5",)
    assert registry.aliases["t/two"].targets == ("openai/gpt-5", "openai/gpt-4.1-mini")


def test_an_inline_key_is_refused(tmp_path):
    path = tmp_path / "router.json"
    path.write_text(json.dumps({
        "providers": {"alpha": {"base_url": "https://alpha.test", "api_key": "sk-nope"}}
    }), encoding="utf-8")
    with pytest.raises(ConfigError, match="vault"):
        load_registry(path)


def test_an_unknown_provider_in_an_alias_is_named(tmp_path):
    path = tmp_path / "router.json"
    path.write_text(json.dumps({"aliases": {"t/bad": "nope/model"}}), encoding="utf-8")
    with pytest.raises(ConfigError, match="unknown provider 'nope'"):
        load_registry(path)


def test_a_top_level_auth_block_is_accepted(tmp_path):
    path = tmp_path / "router.json"
    path.write_text(json.dumps({
        "settings": {"retries": 1},
        "auth": {"enabled": False, "vault_ref": "team-router"},
    }), encoding="utf-8")
    registry = load_registry(path)
    assert registry.settings.auth_enabled is False
    assert registry.settings.auth_vault_ref == "team-router"


def test_a_malformed_number_is_a_config_error(tmp_path):
    path = tmp_path / "router.json"
    path.write_text(json.dumps({"settings": {"retries": "many"}}), encoding="utf-8")
    with pytest.raises(ConfigError, match="retries|settings"):
        load_registry(path)


def test_a_bad_strategy_is_refused(tmp_path):
    path = tmp_path / "router.json"
    path.write_text(json.dumps({"aliases": {"t/bad": {
        "model": "openai/gpt-5", "strategy": "fastest"}}}), encoding="utf-8")
    with pytest.raises(ConfigError, match="unknown strategy"):
        load_registry(path)


def test_strategy_names_are_normalised():
    assert normalize_strategy("lowest_latency") == "lowest-latency"
    assert normalize_strategy("Round Robin") == "round-robin"
    assert normalize_strategy("CHEAPEST") == "cheapest"


def test_anthropic_and_openai_urls():
    anthropic = Provider(id="a", base_url="https://api.anthropic.com", api="anthropic")
    assert anthropic.chat_url() == "https://api.anthropic.com/v1/messages"
    assert anthropic.models_url() == "https://api.anthropic.com/v1/models"
    openai = Provider(id="o", base_url="https://api.openai.com/v1", api="openai")
    assert openai.chat_url() == "https://api.openai.com/v1/chat/completions"
    assert openai.models_url() == "https://api.openai.com/v1/models"


def test_data_root_honours_the_router_override(tmp_path, monkeypatch):
    target = tmp_path / "custom"
    monkeypatch.setenv("NAVIG_ROUTER_DATA", str(target))
    assert config_mod.data_root() == target


def test_provider_requires_key_except_for_localhost():
    assert Provider(id="x", base_url="https://x.test", key_ref="vault:x").requires_key
    assert not Provider(id="x", base_url="http://127.0.0.1:9/v1", key_ref="vault:x").requires_key
    assert not Provider(id="x", base_url="http://localhost:9/v1", key_ref="").requires_key


def test_public_snapshot_never_contains_a_key_value():
    registry = load_registry()
    payload = registry.public()
    text = json.dumps(payload)
    assert "vault:" in text
    assert "sk-" not in text
    assert payload["providers"]["anthropic"]["key"] == "vault:anthropic"
