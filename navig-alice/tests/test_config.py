"""Settings resolution and secret masking."""

from __future__ import annotations

import pytest

from navig_alice.config import (
    DEFAULT_IOT_BASE_URL,
    DEFAULT_PORT,
    DEFAULT_TIMEOUT,
    Settings,
    is_loopback_host,
    mask_secret,
)


def test_defaults_are_the_documented_ones():
    settings = Settings()
    assert settings.host == "127.0.0.1"
    assert settings.port == DEFAULT_PORT == 8791
    assert settings.timeout == DEFAULT_TIMEOUT == 3.5
    assert settings.iot_base_url == DEFAULT_IOT_BASE_URL
    assert settings.iot_token == ""
    assert settings.store_user_state is False


def test_loopback_detection():
    for host in ("127.0.0.1", "localhost", "::1"):
        assert is_loopback_host(host) is True
    for host in ("0.0.0.0", "192.168.1.10", "example.com", ""):
        assert is_loopback_host(host) is False


@pytest.mark.parametrize(
    ("value", "masked"),
    [
        ("", ""),
        ("short", "••••"),
        ("y0_AgAAAAabcdefghijklmnop", "y0_AgA…mnop"),
    ],
)
def test_mask_secret_keeps_only_a_recognisable_prefix_and_suffix(value, masked):
    assert mask_secret(value) == masked


def test_masking_never_reveals_a_token_fully():
    token = "y0_AgAAAA-super-secret-token-value"
    assert token not in mask_secret(token)
    assert Settings(iot_token=token).masked_token() == mask_secret(token)


def test_a_skill_id_is_masked_for_display():
    masked = Settings(skill_id="3ad36498-f5rd-4079-b14b-788652932056").masked_skill_id()
    assert masked.startswith("3ad36498")
    assert masked.endswith("2056")
    assert "3ad36498-f5rd-4079-b14b-788652932056" != masked


def test_public_dict_never_carries_a_raw_secret():
    settings = Settings(skill_id="skill-uuid-0000000000", webhook_secret="hook-secret",
                        iot_token="y0_AgAAAA-secret-token")
    data = settings.public_dict()
    rendered = repr(data)
    assert "hook-secret" not in rendered
    assert "y0_AgAAAA-secret-token" not in rendered
    assert data["skill_id_configured"] is True
    assert data["webhook_secret_configured"] is True
    assert data["iot_token_configured"] is True


def test_load_reads_the_token_from_the_environment(monkeypatch):
    monkeypatch.setenv("YANDEX_IOT_TOKEN", "y0_AgAAAA-env-token")
    assert Settings.load().iot_token == "y0_AgAAAA-env-token"


def test_load_reads_the_skill_id_from_the_environment(monkeypatch):
    monkeypatch.setenv("NAVIG_ALICE_SKILL_ID", "env-skill")
    assert Settings.load().skill_id == "env-skill"


def test_a_bad_port_override_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("NAVIG_ALICE_PORT", "not-a-port")
    assert Settings.load().port == DEFAULT_PORT


def test_an_out_of_range_port_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("NAVIG_ALICE_PORT", "70000")
    assert Settings.load().port == DEFAULT_PORT


def test_the_timeout_is_clamped_below_the_dialogs_deadline(monkeypatch):
    monkeypatch.setenv("NAVIG_ALICE_TIMEOUT", "60")
    assert Settings.load().timeout <= 4.0
    monkeypatch.setenv("NAVIG_ALICE_TIMEOUT", "0.01")
    assert Settings.load().timeout >= 0.5


def test_the_webhook_secret_and_base_url_can_be_overridden(monkeypatch):
    monkeypatch.setenv("NAVIG_ALICE_WEBHOOK_SECRET", "hook")
    settings = Settings.load()
    assert settings.webhook_secret == "hook"
    assert settings.iot_base_url == DEFAULT_IOT_BASE_URL
