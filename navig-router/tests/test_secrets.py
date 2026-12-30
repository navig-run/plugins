"""Vault references resolve lazily, and no value escapes into an error or a log."""

from __future__ import annotations

import json

import pytest
from navig_router.redact import redact_headers, redact_mapping, redact_text
from navig_router.secrets import SecretError, SecretResolver


class _Secret:
    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value


class _Credential:
    def __init__(self, credential_id: str, data: dict[str, str]) -> None:
        self.id = credential_id
        self.data = data


class _Info:
    def __init__(self, credential_id: str) -> None:
        self.id = credential_id


class FakeVault:
    def __init__(self) -> None:
        self.raw: dict[str, str] = {}
        self.credentials: dict[str, _Credential] = {}
        self.calls: list[str] = []
        self.unreadable: set[str] = set()

    def put_raw(self, label: str, value: str) -> None:
        self.raw[label] = value

    def put_credential(self, credential_id: str, data: dict[str, str]) -> None:
        self.credentials[credential_id] = _Credential(credential_id, data)

    def get_secret(self, label: str):
        self.calls.append(f"secret:{label}")
        if label in self.unreadable:
            raise RuntimeError("unreadable")
        if label not in self.raw:
            raise KeyError(label)
        return _Secret(self.raw[label])

    def get(self, target: str, caller: str = ""):
        self.calls.append(f"get:{target}")
        return None

    def get_api_key(self, target: str, caller: str = ""):
        self.calls.append(f"api_key:{target}")
        return None

    def list_creds(self):
        return [_Info(credential_id) for credential_id in self.credentials]

    def get_by_id(self, credential_id: str, caller: str = ""):
        self.calls.append(f"by_id:{credential_id}")
        return self.credentials.get(credential_id)


def test_vault_label_resolves():
    vault = FakeVault()
    vault.put_raw("anthropic", "sk-ant-real")
    assert SecretResolver(backend=vault).resolve("vault:anthropic") == "sk-ant-real"


def test_a_json_credential_payload_is_unwrapped():
    vault = FakeVault()
    vault.put_raw("openai", json.dumps({"api_key": "sk-openai-real", "org": "x"}))
    assert SecretResolver(backend=vault).resolve("vault:openai") == "sk-openai-real"


def test_an_id_prefix_resolves_through_list_creds():
    vault = FakeVault()
    vault.put_credential("8696d644-aaaa-bbbb-cccc-000000000000", {"api_key": "sk-by-id"})
    assert SecretResolver(backend=vault).resolve("vault:8696d644") == "sk-by-id"


def test_a_missing_reference_is_named_but_never_a_value():
    resolver = SecretResolver(backend=FakeVault())
    with pytest.raises(SecretError) as caught:
        resolver.resolve("vault:nowhere")
    assert caught.value.status == "missing"
    assert "nowhere" in str(caught.value)
    assert "sk-" not in str(caught.value)
    assert resolver.status("vault:nowhere") == "missing"


def test_an_ambiguous_prefix_refuses_to_guess():
    vault = FakeVault()
    vault.put_credential("abcd1234-0001", {"api_key": "one"})
    vault.put_credential("abcd1234-0002", {"api_key": "two"})
    resolver = SecretResolver(backend=vault)
    with pytest.raises(SecretError) as caught:
        resolver.resolve("vault:abcd1234")
    assert caught.value.status == "ambiguous"
    assert resolver.status("vault:abcd1234") == "ambiguous"


def test_env_references_are_supported(monkeypatch):
    monkeypatch.setenv("ROUTER_TEST_KEY", "env-value")
    assert SecretResolver().resolve("env:ROUTER_TEST_KEY") == "env-value"


def test_resolution_is_cached_until_invalidated():
    vault = FakeVault()
    vault.put_raw("alpha", "sk-alpha")
    resolver = SecretResolver(backend=vault, ttl=60)
    assert resolver.resolve("vault:alpha") == "sk-alpha"
    calls = len(vault.calls)
    assert resolver.resolve("vault:alpha") == "sk-alpha"
    assert len(vault.calls) == calls
    resolver.invalidate()
    resolver.resolve("vault:alpha")
    assert len(vault.calls) > calls


def test_redaction_scrubs_every_key_shape():
    text = (
        "Authorization: Bearer sk-ant-secret123 and api_key=sk-proj-abcdef123456 "
        "plus nvr_local-token-123456 and AIzaSyA123456789012345678901234567890"
    )
    cleaned = redact_text(text)
    assert "sk-ant-secret123" not in cleaned
    assert "sk-proj-abcdef123456" not in cleaned
    assert "nvr_local-token-123456" not in cleaned
    assert "AIzaSy" not in cleaned
    assert "***" in cleaned


def test_redaction_is_deep_and_drops_secret_headers():
    payload = {
        "error": "dict has sk-secret-123456",
        "headers": {"Authorization": "Bearer abcdef123456", "x-api-key": "sk-live-999999"},
        "nested": [{"token": "plain-token"}],
    }
    clean = redact_mapping(payload)
    rendered = json.dumps(clean)
    assert "sk-secret-123456" not in rendered
    assert "abcdef123456" not in rendered
    assert "plain-token" not in rendered
    headers = redact_headers({
        "Authorization": "Bearer abcdef", "user-agent": "curl/8",
        "x-api-key": "sk-xxxxxx",
    })
    assert headers == {"user-agent": "curl/8"}
