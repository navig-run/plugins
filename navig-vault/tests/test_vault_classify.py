"""Vault classification — issuer/website from a value's shape, names, duplicates.

Values in these tests are synthetic shapes (never real secrets). The apply test
runs on a throwaway vault dir and proves organising never rewrites a secret.
"""

from __future__ import annotations

import json

import pytest

from navig_vault import classify as C
from navig_vault.core import Vault


@pytest.mark.parametrize("value,issuer,category", [
    ("EAAVxxxxxxxxxxxxxxxxxxxxxxxx", "Meta (Graph API)", "social"),
    ("ya29.a0xxxxxxxxxxxxxxxxxxxxxx", "Google OAuth (access token)", "social"),
    ("1//0xxxxxxxxxxxxxxxxxxxxxxxxx", "Google OAuth (refresh token)", "social"),
    ("gho_xxxxxxxxxxxxxxxxxxxxxxxxx", "GitHub", "devtools"),
    ("sk-or-v1-xxxxxxxxxxxxxxxxxxxx", "OpenRouter", "ai"),
    ("gsk_xxxxxxxxxxxxxxxxxxxxxxxxx", "Groq", "ai"),
    ("pypi-AgEIxxxxxxxxxxxxxxxxxxxx", "PyPI", "devtools"),
    ("cfut_xxxxxxxxxxxxxxxxxxxxxxxx", "Cloudflare", "infra"),
    ("sk_test_xxxxxxxxxxxxxxxxxxxxx", "Stripe (test)", "payments"),
    ("1234567890:" + "AA" + "x" * 33, "Telegram bot (BotFather)", "messaging"),  # built at runtime: no token-shaped literal in a public mirror
    ("MTE0MzI2ODI0NzIzNjUwOTcwNg" + "." + "GaBcDe" + "." + "x" * 35,  # built at runtime, like the Telegram one
     "Discord bot", "messaging"),
])
def test_value_shapes_name_their_issuer(value, issuer, category):
    g = C.classify("some_item", "", value)
    assert g["issuer"] == issuer and g["category"] == category


def test_path_rules_categorise_without_reading_sensitive_values():
    assert C.is_sensitive("web/stripe.com/me@example.com")
    assert C.is_sensitive("host/vps/ssh_password")
    g = C.classify("host/vps/ssh_password", "", "would-not-be-read")
    assert g["category"] == "hosts"
    # underscore names hit their rule (the \b-vs-"_" bug)
    assert C.classify("google/oauth_client_id", "", None)["category"] == "social"


def test_hint_never_exceeds_four_chars_and_skips_short_values():
    assert C.hint("EAAVabcdefghijklmnop") == "EAAV…"
    assert C.hint("short-value") == ""
    assert C.hint(None) == ""


def test_value_of_reads_raw_and_json_payloads():
    assert C.value_of(b"gsk_raw") == "gsk_raw"
    assert C.value_of(json.dumps({"api_key": "sk-x"}).encode()) == "sk-x"
    assert C.value_of(json.dumps({"nested": {"a": 1}}).encode()) is None
    assert C.value_of(b"\xff\xfe") is None


def test_suggested_names_are_unique_and_readable():
    labels = ["telegram_user_api_id", "telegram_user_api_hash", "pushover_app_token",
              "pushover_user_key", "youtube/client_secret", "google/oauth_client_secret",
              "host/vps/database.root_password", "web-session/tiktok.com/default",
              "instagram@1784", "connection/claude-max/34810c1a"]
    names = [C.suggest_label(lb, C.classify(lb, "", None)) for lb in labels]
    assert len(set(names)) == len(names)
    assert names[0] == "Telegram user API — api id"
    assert names[2] == "Pushover — app token"
    assert names[6] == "Server vps — database root password"
    assert names[8] == "Instagram token (account 1784)"


def test_plan_names_only_unnamed_and_tags_duplicates():
    recs = [
        {"id": "1", "label": "groq", "provider": "groq",
         "metadata": {"label": "Groq API key", "tags": ["keep"]}, "value": "gsk_SAMEVALUE123"},
        {"id": "2", "label": "groq/api_key", "provider": "", "metadata": {},
         "value": "gsk_SAMEVALUE123"},
        {"id": "3", "label": "xai", "provider": "xai", "metadata": {"category": "custom"},
         "value": "xai-unique-value-1"},
    ]
    rows = {r["label"]: r for r in C.plan_items(recs)}
    assert "label" not in rows["groq"]["changes"]                 # existing name kept
    assert rows["groq/api_key"]["changes"]["label"] == "Groq — api key"
    assert "duplicate-of:groq/api_key" in rows["groq"]["tags"]
    assert "keep" in rows["groq"]["tags"]                         # tags merged
    assert "duplicate-of:groq" in rows["groq/api_key"]["tags"]
    assert "category" not in rows["xai"]["changes"]               # never overwritten
    assert all("value" not in r for r in rows.values())           # values never returned


def test_apply_on_a_real_vault_never_rewrites_a_secret(tmp_path):
    v = Vault(vault_dir=tmp_path)
    try:
        v.put("groq/api_key", b"gsk_RAW_ONE_VALUE_123456")
        v.put("openai", json.dumps({"api_key": "sk-proj-abcdefghijklmnop"}).encode())
        recs = [{"id": i.id, "label": i.label, "provider": i.provider,
                 "metadata": dict(i.metadata), "value": C.value_of(v.get_bytes(i.label))}
                for i in v.list()]
        for r in C.plan_items(recs):
            ch = dict(r["changes"])
            assert v.update(r["id"], label=ch.pop("label", None), metadata=ch or None)
        assert v.get_bytes("groq/api_key") == b"gsk_RAW_ONE_VALUE_123456"
        assert json.loads(v.get_bytes("openai")) == {"api_key": "sk-proj-abcdefghijklmnop"}
        meta = {i.label: i.metadata for i in v.list()}
        assert meta["groq/api_key"]["label"] == "Groq — api key"
        assert meta["openai"]["issuer"] == "OpenAI" and meta["openai"]["category"] == "ai"
    finally:
        v._store.close()
