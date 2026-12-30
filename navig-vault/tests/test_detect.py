"""Secret detection: high precision first; entropy alone is never more than "possible"."""

from __future__ import annotations

import pytest

from navig_vault.detect import CONFIRMED, LIKELY, ORDINARY, POSSIBLE, detect


@pytest.mark.parametrize(("name", "value", "level"), [
    ("ANTHROPIC", "sk-ant-api03-" + "a" * 40, CONFIRMED),
    ("WHATEVER", "ghp_" + "A1b2C3d4" * 5, CONFIRMED),
    ("AWS_KEY", "AKIA" + "ABCDEFGHIJKLMNOP", CONFIRMED),
    ("SLACK", "xox" + "b-1234567890-abcdefghij", CONFIRMED),  # split: no token-shaped literal ships in a public mirror
    ("CERT", "-----BEGIN RSA PRIV" + "ATE KEY-----\nMIIE...", CONFIRMED),  # split, like the tokens
    ("DATABASE_PASSWORD", "hunter2-long-enough", LIKELY),
    ("stripeSecretKey", "abcdefgh12345678", LIKELY),
    ("DATABASE_URL", "postgres://app:s3cr3t-pw@db:5432/app", LIKELY),
    ("API_TOKEN", "short", POSSIBLE),
    ("WEBHOOK", "Zq8mT2xV9pL4kR7wN1cB6hY3sD5fG0jA", POSSIBLE),
    ("BUILD_HASH", "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08", ORDINARY),
])
def test_levels(name, value, level):
    assert detect(name, value).level == level


@pytest.mark.parametrize(("name", "value"), [
    ("PORT", "3000"),
    ("NODE_ENV", "development"),
    ("DEBUG", "true"),
    ("API_KEY", ""),
    ("API_KEY", "your_api_key_here"),
    ("API_KEY", "changeme"),
    ("API_KEY", "<paste-your-key>"),
    ("API_KEY", "vault://openai/api_key"),
    ("DB_URL", "postgres://app:${VAULT:db/pw}@db/app"),
    ("CLIENT_ID", "1234567890-abcdefghijklmnop.apps.example"),
    ("TOKEN_URL", "https://auth.example.com/oauth/token"),
    ("STRIPE_PUBLISHABLE_KEY", "pk_live_abcdefghijklmnop1234"),
    ("SECRET_KEY_PATH", "/etc/app/secret.key"),
    ("PRIMARY_KEY_COLUMN", "id"),
    ("DATABASE_URL", "postgres://app@db:5432/app"),
])
def test_ordinary_values_stay_ordinary(name, value):
    assert detect(name, value).level == ORDINARY, detect(name, value)


def test_detection_never_returns_the_value():
    secret = "hunter2-long-enough"
    det = detect("DB_PASSWORD", secret)
    assert secret not in repr(det)


@pytest.mark.parametrize(("name", "value"), [
    ("hidePassword", "Hide password"),
    ("settings.security.showPassword", "Show password"),
    ("tokenHint", "Paste your token here, then press Save."),
    ("PASSWORD_LABEL_RU", "Показать пароль"),
])
def test_a_label_under_a_secret_name_is_not_a_secret(name, value):
    # A locale file names its strings after what they describe: 57 copies of
    # "Hide password" were reported as one leaked secret pasted in 57 places.
    det = detect(name, value)
    assert det.level == POSSIBLE, det
    assert not det.is_secret


@pytest.mark.parametrize("value", ["hunter2 with-digits 42", "p@ss w0rd!", "Tr0ub4dor&3 x"])
def test_a_spaced_value_with_symbols_or_digits_stays_a_secret(value):
    assert detect("DB_PASSWORD", value).level == LIKELY


@pytest.mark.parametrize("value", [
    "Secret / API key / password *",
    "Paste a token, a key, or a file:\n• one per line\n• no quotes\n• key-value pairs",
    "At least 8 characters",
    "Password must be at least {{min}} characters.",
    "Mot de passe oublié ?",
    "Neues Passwort (mindestens 8 Zeichen)",
])
def test_ui_copy_with_numbers_punctuation_and_placeholders_is_text(value):
    assert detect("newPasswordPlaceholder", value).level == POSSIBLE


@pytest.mark.parametrize("value", ["sunshine-and-rain", "Réessayer", "correct8horse battery"])
def test_one_word_or_a_mixed_token_is_not_waved_through(value):
    assert detect("DB_PASSWORD", value).level == LIKELY


@pytest.mark.parametrize(("name", "value"), [
    # Shapes measured on a real project's tracked .env.example / .env.*.template files.
    ("STRIPE_SECRET_KEY", "sk_test_..."),
    ("STRIPE_WEBHOOK_SECRET", "whsec_your_webhook_secret"),
    ("JWT_SECRET", "replace_with_a_long_random_string"),
    ("JWT_SECRET", "development_change_me_please"),
    ("DEV_RESET_PASSWORD", "dev-change-me-now"),
    ("SUPABASE_SERVICE_ROLE_KEY", "eyJhbGciOiJIUzI1NiIs..."),
    ("API_TOKEN", "tok_XXXXXXXXXXXXXXXX"),
    ("password", "{{ $randomString(12) }}"),
    ("CLIENT_SECRET", "<%= ENV['CLIENT_SECRET'] %>"),
])
def test_a_placeholder_written_into_a_value_is_not_a_secret(name, value):
    assert detect(name, value).level == ORDINARY


@pytest.mark.parametrize(("name", "value", "level"), [
    # A known format wins over a "..." inside it.
    ("CERT", "-----BEGIN RSA PRIV" + "ATE KEY-----\nMIIE...", CONFIRMED),
    # A URL keeps its password check, even on a placeholder-looking host.
    ("DATABASE_URL", "postgres://app:s3cr3t-pw@db.example.org:5432/app", LIKELY),
    # "your" only counts as a word between separators; mixed-case x is a random key.
    ("API_KEY", "q8yourZq2mT9xV4pL7kR1wN6", LIKELY),
    ("API_KEY", "q8xXxXZq2mT9xV4pL7kR1wN6", LIKELY),
])
def test_a_real_secret_is_not_read_as_a_placeholder(name, value, level):
    assert detect(name, value).level == level


def test_a_supabase_anon_key_is_public_but_the_service_role_key_is_not():
    jwt_like = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" + "." + "Zq8mT2xV9pL4kR7wN1cB6hY3sD5fG0jA"
    assert not detect("SUPABASE_ANON_KEY", jwt_like).is_secret
    assert not detect("VITE_SUPABASE_ANON_KEY", jwt_like).is_secret
    assert detect("SUPABASE_SERVICE_ROLE_KEY", jwt_like).is_secret
