"""Pairing and vault-backed token storage."""

from __future__ import annotations

import pytest

from navig_youtube_music import auth as authmod
from navig_youtube_music.errors import MusicError


class FakeCredential:
    def __init__(self, data: dict) -> None:
        self.id = "cred-1"
        self.data = data


class FakeVault:
    def __init__(self) -> None:
        self.credential: FakeCredential | None = None
        self.added = 0
        self.updated = 0
        self.deleted = 0

    def get(self, label, caller=""):
        return self.credential

    def add(self, provider, credential_type, data, metadata=None):
        self.added += 1
        self.credential = FakeCredential(data)
        return self.credential

    def update(self, credential_id, data):
        self.updated += 1
        self.credential = FakeCredential(data)

    def delete(self, credential_id):
        self.deleted += 1
        self.credential = None
        return True


@pytest.fixture
def vault(monkeypatch):
    fake = FakeVault()
    monkeypatch.setattr(authmod, "_vault", lambda: fake)
    return fake


def test_token_is_stored_in_the_vault_not_on_disk(vault):
    authmod.save_token("secret-token", app_version="1.8.4")
    assert vault.added == 1
    assert authmod.load_token() == "secret-token"


def test_replacing_an_existing_token_updates_the_credential(vault):
    authmod.save_token("one")
    authmod.save_token("two")
    assert vault.updated == 1
    assert authmod.load_token() == "two"


def test_forget_token_deletes_the_credential(vault):
    authmod.save_token("tok")
    assert authmod.forget_token() is True
    assert vault.deleted == 1
    assert authmod.load_token() == ""


def test_env_override_wins_for_automation(monkeypatch, vault):
    monkeypatch.setenv(authmod.TOKEN_ENV, "env-token")
    assert authmod.load_token() == "env-token"
    status = authmod.token_status()
    assert status.source == "env"
    assert status.present is True


def test_unpaired_status_has_a_next_step(monkeypatch):
    monkeypatch.delenv(authmod.TOKEN_ENV, raising=False)
    monkeypatch.setattr(authmod, "load_token", lambda: "")
    status = authmod.token_status()
    assert status.present is False
    assert "navig music attach" in status.hint


def test_pair_returns_and_stores_the_token(monkeypatch, vault):
    from fakes import FakeNativeApi  # noqa: PLC0415 - tests dir on sys.path via conftest

    api = FakeNativeApi()
    codes = []
    token = authmod.pair(api, app_version="1.0.0", on_code=codes.append)
    assert token == "paired-token"
    assert codes == ["ABC123"]
    assert authmod.load_token() == "paired-token"


def test_pair_failure_is_typed(monkeypatch, vault):
    from fakes import FakeNativeApi  # noqa: PLC0415 - tests dir on sys.path via conftest

    api = FakeNativeApi()
    api.auth_request_code = lambda *a, **k: "WRONG"
    api.auth_code = "OTHER"
    with pytest.raises(MusicError) as exc:
        authmod.pair(api, app_version="1.0.0")
    assert exc.value.code == "AUTH_DENIED"


def test_empty_token_is_never_stored(vault):
    with pytest.raises(MusicError) as exc:
        authmod.save_token("   ")
    assert exc.value.code == "INVALID_INPUT"
    assert vault.added == 0


def test_missing_vault_is_an_explicit_failure(monkeypatch):
    def missing():
        raise MusicError("VAULT_UNAVAILABLE", "no vault")

    monkeypatch.setattr(authmod, "_vault", missing)
    assert authmod.load_token() == "", "a status read degrades instead of raising"
    with pytest.raises(MusicError) as exc:
        authmod.save_token("tok")
    assert exc.value.code == "VAULT_UNAVAILABLE"
