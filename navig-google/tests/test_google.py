"""navig-google: grounded request shape, response parsing, key safety — all without the network."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_google import client
from navig_google.commands.google import app

runner = CliRunner()

RESPONSE = {
    "candidates": [{
        "content": {"parts": [{"text": "AI provenance is the audit trail of agent changes."}]},
        "groundingMetadata": {
            "groundingChunks": [
                {"web": {"uri": "https://a.example/provenance", "title": "Provenance explained"}},
                {"web": {"uri": "https://a.example/provenance", "title": "duplicate"}},
                {"web": {"uri": "https://b.example/audit", "title": "Agent audit trails"}},
            ],
            "searchEntryPoint": {"renderedContent": "<div>search</div>"},
        },
    }],
    "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 30, "totalTokenCount": 42},
}


@pytest.fixture(autouse=True)
def no_key(monkeypatch):
    for name in client.KEY_VARS:
        monkeypatch.delenv(name, raising=False)
    client._real_api_key = client.api_key
    monkeypatch.setattr(client, "api_key", lambda: "")
    return None


def test_the_request_asks_for_search_grounding_by_default():
    body = client.build_body("what is provenance?")
    assert body["tools"] == [{"google_search": {}}]
    assert body["contents"][0]["parts"][0]["text"] == "what is provenance?"


def test_grounding_can_be_switched_off():
    body = client.build_body("what is provenance?", grounding=False)
    assert "tools" not in body


def test_the_answer_and_cited_sources_are_parsed():
    parsed = client.parse_response(RESPONSE)
    assert parsed["answer"].startswith("AI provenance is")
    assert [s["uri"] for s in parsed["sources"]] == [
        "https://a.example/provenance", "https://b.example/audit"]
    assert parsed["usage"]["total_tokens"] == 42


def test_a_key_is_masked_for_display():
    assert client.masked("") == "(none)"
    assert client.masked("short") == "****"
    masked = client.masked("AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ123456")
    assert masked.startswith("AIza") and masked.endswith("3456")
    assert "ABCDEFGHIJKLMNOP" not in masked


def test_env_keys_are_resolved_in_order(monkeypatch):
    monkeypatch.setattr(client, "api_key", client._real_api_key)
    monkeypatch.setenv("GOOGLE_API_KEY", "third")
    monkeypatch.setenv("GEMINI_API_KEY", "second")
    monkeypatch.setenv("NAVIG_GOOGLE_API_KEY", "first")
    assert client.api_key() == "first"
    monkeypatch.delenv("NAVIG_GOOGLE_API_KEY")
    assert client.api_key() == "second"


def test_asking_without_a_key_is_actionable(monkeypatch):
    monkeypatch.setattr(client, "api_key", lambda: "")
    with pytest.raises(client.GoogleError) as excinfo:
        client.ask("anything")
    assert "google.api_key" in excinfo.value.hint
    assert "GEMINI_API_KEY" in excinfo.value.hint


def test_an_empty_question_is_refused():
    with pytest.raises(client.GoogleError):
        client.ask("   ")


def test_a_401_is_reported_without_the_key(monkeypatch):
    monkeypatch.setattr(client, "api_key", lambda: "AIzaSECRETSECRETSECRETSECRET1234")

    def boom(url, body, timeout):
        raise client.urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(client, "_http_post", boom)
    with pytest.raises(client.GoogleError) as excinfo:
        client.ask("q")
    text = str(excinfo.value)
    assert "rejected the API key" in text
    assert "SECRETSECRET" not in text


def test_status_reports_a_masked_key(monkeypatch):
    monkeypatch.setattr(client, "api_key", lambda: "AIzaABCDEFGHIJKLMNOPQRSTUV")
    data = client.status()
    assert data["ok"] is True
    assert data["key"].startswith("AIza")


def test_the_cli_prints_answer_and_sources(monkeypatch):
    monkeypatch.setattr(client, "ask", lambda q, **kw: {
        "ok": True, "answer": "Grounded answer.", "sources": [
            {"title": "A", "uri": "https://a.example"}],
        "usage": {"total_tokens": 5}, "model": "gemini-2.5-flash", "grounded": True,
        "elapsed_s": 1.2,
    })
    result = runner.invoke(app, ["ask", "what is provenance?"])
    assert result.exit_code == 0, result.output
    assert "Grounded answer." in result.output
    assert "https://a.example" in result.output


def test_the_cli_answers_json(monkeypatch):
    monkeypatch.setattr(client, "ask", lambda q, **kw: {
        "ok": True, "answer": "Grounded answer.", "sources": [],
        "usage": {}, "model": "gemini-2.5-flash", "grounded": True, "elapsed_s": 0.5,
    })
    result = runner.invoke(app, ["ask", "q", "--json"])
    payload = json.loads(result.output)
    assert payload["answer"] == "Grounded answer."


def test_the_cli_status_without_a_key_exits_nonzero(monkeypatch):
    monkeypatch.setattr(client, "api_key", lambda: "")
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 1
    assert "aistudio.google.com/apikey" in result.output


def test_a_key_kept_in_the_vault_is_found_last(monkeypatch):
    from navig_sdk import keys

    monkeypatch.setattr(client, "api_key", client._real_api_key)
    monkeypatch.setattr(client, "_config_key", lambda: "")
    monkeypatch.setattr(keys, "api_key", lambda name, **kw: "vaulted" if name == "google_ai" else None)
    assert client.api_key() == "vaulted"
    monkeypatch.setattr(client, "_config_key", lambda: "configured")
    assert client.api_key() == "configured"
