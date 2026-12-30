"""Vault.update(label=…/metadata=…) must never rewrite the secret itself.

The bug: a metadata- or label-only update decrypted the payload, tried
``json.loads`` on it, and on a RAW secret (what ``vault set <path>`` stores —
an API key, a token) fell back to ``{}`` and wrote ``b"{}"`` back. Renaming an
item with ``vault edit --label`` therefore wiped it. Every test here runs on a
throwaway vault dir (key from that dir's own salt — the real vault is untouched).
"""

from __future__ import annotations

import json

import pytest

from navig_vault.core import Vault


@pytest.fixture
def vault(tmp_path):
    v = Vault(vault_dir=tmp_path)
    yield v
    v._store.close()


def _item_id(v: Vault, label: str) -> str:
    item = next(i for i in v.list() if i.label == label)
    return item.id


def test_label_only_update_keeps_a_raw_secret(vault):
    vault.put("groq/api_key", b"gsk_RAW_SECRET_VALUE_1234567890")
    assert vault.update(_item_id(vault, "groq/api_key"), label="Groq API key") is True
    assert vault.get_bytes("groq/api_key") == b"gsk_RAW_SECRET_VALUE_1234567890"


def test_metadata_only_update_keeps_a_raw_secret_and_merges(vault):
    vault.put("youtube/refresh_token", b"1//0RAWREFRESH", metadata={"label": "kept"})
    vid = _item_id(vault, "youtube/refresh_token")
    assert vault.update(vid, metadata={"category": "social", "tags": ["google"]}) is True
    assert vault.get_bytes("youtube/refresh_token") == b"1//0RAWREFRESH"
    item = next(i for i in vault.list() if i.id == vid)
    assert item.metadata["category"] == "social"
    assert item.metadata["tags"] == ["google"]
    assert item.metadata["label"] == "kept"          # merge, never replace


def test_metadata_only_update_keeps_a_json_secret_byte_identical(vault):
    payload = json.dumps({"api_key": "sk-x", "extra": 1}).encode()
    vault.put("openai", payload)
    assert vault.update(_item_id(vault, "openai"), metadata={"issuer": "OpenAI"}) is True
    assert vault.get_bytes("openai") == payload


def test_data_update_still_merges_json_fields(vault):
    vault.put("svc", json.dumps({"a": 1, "b": 2}).encode())
    assert vault.update(_item_id(vault, "svc"), data={"b": 3}) is True
    assert json.loads(vault.get_bytes("svc")) == {"a": 1, "b": 3}


def test_data_update_refuses_to_merge_into_a_raw_secret(vault):
    """Merging fields into a non-JSON secret would replace it with a dict of the
    new fields only — refuse instead of silently dropping the original value."""
    vault.put("raw", b"plain-token-value")
    assert vault.update(_item_id(vault, "raw"), data={"x": 1}) is False
    assert vault.get_bytes("raw") == b"plain-token-value"
