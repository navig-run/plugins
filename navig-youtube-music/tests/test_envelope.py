"""The JSON envelope and the typed error contract."""

from __future__ import annotations



from navig_youtube_music import APP_ID, SCHEMA_VERSION
from navig_youtube_music.envelope import fail, ok, redact
from navig_youtube_music.errors import CATEGORIES, MusicError, unsupported

from schema_check import load, schema_root, validate

SCHEMAS = schema_root()


def test_ok_envelope_validates_against_the_shipped_schema():
    payload = ok("now", {"track": None}, transport="native-api")
    errors = validate(payload, load(SCHEMAS / "envelope.schema.json"), root=SCHEMAS)
    assert errors == []
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["app"] == APP_ID
    assert payload["ok"] is True
    assert payload["error"] is None
    assert len(payload["request_id"]) >= 8


def test_fail_envelope_carries_a_typed_error_and_validates():
    error = MusicError(
        "AUTH_REQUIRED",
        "pair first",
        "Run navig music attach.",
        {"port": 13091},
    )
    payload = fail("play", error)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "AUTH_REQUIRED"
    assert payload["error"]["category"] == "auth"
    assert payload["error"]["hint"] == "Run navig music attach."
    errors = validate(payload, load(SCHEMAS / "envelope.schema.json"), root=SCHEMAS)
    assert errors == []
    errors = validate(payload["error"], load(SCHEMAS / "error.schema.json"), root=SCHEMAS)
    assert errors == []


def test_every_error_code_has_a_category():
    for code in CATEGORIES:
        assert CATEGORIES[code] in {
            "usage", "resolution", "auth", "transport", "environment", "app-state",
            "capability", "verification", "operation",
        }, code


def test_unknown_error_code_is_not_silently_accepted():
    error = MusicError("NOT_A_REAL_CODE", "boom")
    assert error.code == "INTERNAL_ERROR"
    assert error.details["original_code"] == "INTERNAL_ERROR"


def test_redaction_removes_credentials_at_any_depth():
    payload = {
        "token": "secret-value",
        "nested": {"authorization": "Bearer abc", "refresh_token": "xyz", "safe": "ok"},
        "rows": [{"cookie": "SID=1"}, {"value": "Bearer topsecret"}],
        "keys": ["plain"],
    }
    cleaned = redact(payload)
    assert cleaned["token"] == "[redacted]"
    assert cleaned["nested"]["authorization"] == "[redacted]"
    assert cleaned["nested"]["refresh_token"] == "[redacted]"
    assert cleaned["nested"]["safe"] == "ok"
    assert cleaned["rows"][0]["cookie"] == "[redacted]"
    assert cleaned["rows"][1]["value"] == "[redacted]"
    assert cleaned["keys"] == ["plain"], "a field named 'keys' is not a credential"


def test_envelope_redacts_even_if_data_contains_a_token():
    payload = ok("status", {"api": {"token": "leaked"}, "note": "Bearer nope"})
    assert payload["data"]["api"]["token"] == "[redacted]"
    assert payload["data"]["note"] == "[redacted]"


def test_unsupported_helper_is_actionable():
    error = unsupported("queue_remove", "no per-item interface", evidence="api routes list")
    assert error.code == "UNSUPPORTED_CAPABILITY"
    assert "queue_remove" in error.message
    assert error.hint == "no per-item interface"
    assert error.details["evidence"] == "api routes list"


def test_retryable_codes_are_marked_and_mutations_are_not():
    assert MusicError("TIMEOUT", "slow").retryable is True
    assert MusicError("VERIFICATION_FAILED", "nope").retryable is False


def test_envelope_meta_reports_plugin_and_schema_versions():
    payload = ok("status", {}, started=0.0)
    assert payload["meta"]["plugin_version"]
    assert payload["meta"]["schema_version"] == SCHEMA_VERSION
    assert isinstance(payload["meta"]["duration_ms"], int)
