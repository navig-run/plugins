"""Credentials and tokens are bound to the eBay environment that minted them.

`ebay env production` used to change only the environment string: the sandbox keyset,
user tokens and app token kept authenticating, and `auth status` still said connected.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import pytest

from navig_ebay.engine import oauth_ebay
from navig_ebay.engine.config import EbayConfigManager
from navig_ebay.engine.models import EbayAuthError, TokenSet


@dataclass
class _Cred:
    id: str
    profile_id: str
    data: dict
    metadata: dict = field(default_factory=dict)


class _FakeVault:
    def __init__(self) -> None:
        self.rows: dict[str, _Cred] = {}

    def get(self, _provider: str, *, profile_id: str, caller: str = "") -> _Cred | None:
        return self.rows.get(profile_id)

    def add(self, *, provider, credential_type, data, profile_id, label, metadata=None) -> None:
        self.rows[profile_id] = _Cred(profile_id, profile_id, dict(data), dict(metadata or {}))

    def update(self, cred_id: str, *, data: dict, metadata: Any = None) -> None:
        row = self.rows[cred_id]
        row.data = dict(data)
        row.metadata = dict(metadata or {})

    def delete(self, cred_id: str) -> bool:
        return self.rows.pop(cred_id, None) is not None


@pytest.fixture
def vault(monkeypatch):
    v = _FakeVault()
    monkeypatch.setattr(oauth_ebay, "_get_vault", lambda: v)
    monkeypatch.delenv("EBAY_ACCESS_TOKEN", raising=False)
    return v


def _auth(tmp_path) -> oauth_ebay.EbayAuth:
    return oauth_ebay.EbayAuth(cfg_mgr=EbayConfigManager(tmp_path / "ebay.yaml"))


def _live_token() -> TokenSet:
    return TokenSet(access="A", refresh="R", expires=int((time.time() + 3600) * 1000))


def test_sandbox_tokens_do_not_authenticate_production(vault, tmp_path) -> None:
    mgr = EbayConfigManager(tmp_path / "ebay.yaml")
    sandbox = _auth(tmp_path)
    sandbox.store_app_credentials("cid", "secret", "ru")
    sandbox.store_tokens(_live_token())
    assert sandbox.is_connected()

    mgr.update(environment="production")
    production = _auth(tmp_path)
    assert production.load_tokens() is None
    assert production.is_connected() is False
    assert production.has_app_credentials() is False
    with pytest.raises(EbayAuthError, match="sandbox"):
        production.load_app_credentials()


def test_sandbox_app_token_is_not_reused_in_production(vault, tmp_path, monkeypatch) -> None:
    mgr = EbayConfigManager(tmp_path / "ebay.yaml")
    vault.add(provider="ebay", credential_type="token", data=_live_token().to_dict(),
              profile_id="app_token", label="x", metadata={"environment": "sandbox"})
    vault.add(provider="ebay", credential_type="api_key",
              data={"client_id": "cid", "client_secret": "s", "ru_name": "ru"},
              profile_id="app", label="x", metadata={"environment": "production"})
    mgr.update(environment="production")
    fetched: list[str] = []

    def _fetch(*, environment, client_id, client_secret):
        fetched.append(environment)
        return TokenSet(access="PROD", expires=int((time.time() + 3600) * 1000))

    monkeypatch.setattr(oauth_ebay, "fetch_app_token", _fetch)
    assert _auth(tmp_path).get_app_token() == "PROD"
    assert fetched == ["production"]
    assert vault.rows["app_token"].metadata["environment"] == "production"


def test_same_environment_tokens_still_load(vault, tmp_path) -> None:
    auth = _auth(tmp_path)
    auth.store_tokens(_live_token())
    assert auth.load_tokens() is not None


def test_switching_environment_clears_environment_bound_defaults(tmp_path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from navig_ebay.commands import ebay as ebay_cmd

    cfg_path = tmp_path / "ebay.yaml"
    monkeypatch.setattr(ebay_cmd, "EbayConfigManager", lambda: EbayConfigManager(cfg_path))
    EbayConfigManager(cfg_path).update(
        default_location_key="SBX-LOC", default_payment_policy_id="1",
        default_return_policy_id="2", default_fulfillment_policy_id="3",
    )
    result = CliRunner().invoke(ebay_cmd.ebay_app, ["env", "production"], input="y\n")
    assert result.exit_code == 0, result.output
    cfg = EbayConfigManager(cfg_path).load()
    assert cfg.environment == "production"
    assert cfg.default_location_key is None
    assert cfg.default_payment_policy_id is None
    assert cfg.default_return_policy_id is None
    assert cfg.default_fulfillment_policy_id is None

    # Re-selecting the SAME environment keeps what the operator set up.
    EbayConfigManager(cfg_path).update(default_location_key="PROD-LOC")
    assert CliRunner().invoke(ebay_cmd.ebay_app, ["env", "production"], input="y\n").exit_code == 0
    assert EbayConfigManager(cfg_path).load().default_location_key == "PROD-LOC"
