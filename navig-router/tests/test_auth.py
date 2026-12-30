"""Per-key auth: minted local tokens, the vault token, and no plaintext at rest."""

from __future__ import annotations

import json

from navig_router.auth import AuthManager


def test_disabled_auth_allows_a_keyless_request(tmp_path):
    auth = AuthManager(tmp_path, enabled=False)
    allowed, method = auth.verify({})
    assert allowed is True and method == "disabled"


def test_bearer_and_x_api_key_are_both_accepted(tmp_path):
    auth = AuthManager(tmp_path)
    token, record = auth.create_token("claude-code")
    assert token.startswith("nvr_")
    assert auth.verify({"Authorization": f"Bearer {token}"}) == (True, "local")
    assert auth.verify({"x-api-key": token}) == (True, "local")
    assert record["label"] == "claude-code"


def test_a_wrong_or_missing_token_is_refused(tmp_path):
    auth = AuthManager(tmp_path)
    auth.create_token("local")
    assert auth.verify({}) == (False, "missing")
    assert auth.verify({"Authorization": "Bearer nvr_wrong"}) == (False, "invalid")
    assert auth.verify({"x-api-key": "not-a-token"}) == (False, "invalid")


def test_only_a_hash_is_stored_and_the_token_is_shown_once(tmp_path):
    auth = AuthManager(tmp_path)
    token, record = auth.create_token("laptop")
    text = (tmp_path / "tokens.json").read_text(encoding="utf-8")
    assert token not in text
    payload = json.loads(text)
    assert payload["tokens"][0]["sha256"] == record["sha256"]
    assert len(record["sha256"]) == 64


def test_the_operator_can_pin_a_vault_token(tmp_path):
    auth = AuthManager(tmp_path, vault_ref="router")
    assert auth.verify({"Authorization": "Bearer stable-team-token"},
                       vault_token="stable-team-token") == (True, "vault")


def test_revoke_by_label_or_prefix(tmp_path):
    auth = AuthManager(tmp_path)
    token, _record = auth.create_token("desk")
    assert auth.revoke_token("desk") is True
    assert auth.verify({"Authorization": f"Bearer {token}"}) == (False, "invalid")
    _token, fresh = auth.create_token("desk")
    assert auth.revoke_token(fresh["id"][:6]) is True
    assert auth.revoke_token("never-existed") is False


def test_status_counts_without_values(tmp_path):
    auth = AuthManager(tmp_path)
    auth.create_token("one")
    auth.create_token("two")
    status = auth.status(vault_token="")
    assert status["local_tokens"] == 2
    assert status["labels"] == ["one", "two"]
    assert status["vault_token"] == "missing"
    assert "sha256" not in json.dumps(status)
