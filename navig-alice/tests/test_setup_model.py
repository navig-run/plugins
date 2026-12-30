"""The console specification and the go-live runbook."""

from __future__ import annotations

import json

import pytest

from navig_alice.config import Settings
from navig_alice.setup_steps import (
    CLOUDFLARED_CANDIDATES,
    DIALOGS_CONSOLE_URL,
    cloudflared_path,
    model_document,
    setup_steps,
    validate_model,
)
from navig_alice.intents import INTENT_NAMES


def test_the_runbook_has_the_full_console_and_tunnel_flow():
    steps = setup_steps(Settings(port=8791))
    text = " ".join(
        f"{step.title} {' '.join(step.commands)} {step.note}" for step in steps
    ).lower()
    assert len(steps) >= 8
    for fragment in ("serve", "tunnel", "dialogs.yandex.ru", "webhook", "skill id",
                     "alice test"):
        assert fragment in text
    commands = " ".join(command for step in steps for command in step.commands)
    assert "navig alice serve --host 127.0.0.1 --port 8791" in commands
    assert "tunnel --url http://127.0.0.1:8791" in commands
    assert "/alice" in commands
    assert DIALOGS_CONSOLE_URL in commands


def test_the_runbook_names_the_cloudflared_path_when_found(monkeypatch):
    import navig_alice.setup_steps as module

    monkeypatch.setattr(module, "cloudflared_path", lambda: r"C:\bin\cloudflared.exe")
    steps = setup_steps(Settings())
    commands = " ".join(command for step in steps for command in step.commands)
    assert r"C:\bin\cloudflared.exe" in commands


def test_the_windows_cloudflared_location_is_one_of_the_candidates():
    assert r"C:\Program Files (x86)\cloudflared\cloudflared.exe" in CLOUDFLARED_CANDIDATES


def test_cloudflared_path_returns_a_string():
    assert isinstance(cloudflared_path(), str)


def test_the_webhook_step_says_yandex_has_no_secret_header():
    steps = setup_steps(Settings())
    assert any("does not sign" in step.note for step in steps)


def test_the_runbook_covers_the_station_token():
    steps = setup_steps(Settings())
    commands = " ".join(command for step in steps for command in step.commands)
    assert "YANDEX_IOT_TOKEN" in commands
    assert "iot:view" in commands


def test_the_model_document_is_valid():
    document = model_document(Settings(port=8791), devices=[{"name": "Desk lamp"}])
    assert validate_model(document) == []
    assert document["skill"]["type"] == "dialog"
    assert document["skill"]["name"] == "NAVIG"
    assert document["skill"]["activation_name"] == "navig"
    assert document["webhook"]["local_url"] == "http://127.0.0.1:8791/alice"
    assert document["devices"] == ["Desk lamp"]
    assert {item["name"] for item in document["intents"]} == set(INTENT_NAMES)


def test_the_model_document_carries_all_three_example_sets():
    document = model_document(Settings())
    assert document["example_prompts"]["ru"]
    assert document["example_prompts"]["en"]
    assert document["example_prompts"]["fr"]


def test_the_model_document_can_be_renamed():
    document = model_document(Settings(), name="Дом", activation="дом")
    assert document["skill"]["name"] == "Дом"
    assert document["skill"]["activation_name"] == "дом"
    assert any("Дом" in phrase for phrase in document["activation_phrases"])


def test_the_model_document_is_json_serialisable():
    document = model_document(Settings(), devices=[{"id": "x", "name": "Lamp"}])
    assert json.loads(json.dumps(document))["devices"] == ["Lamp"]


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (lambda doc: doc.pop("skill"), "skill"),
        (lambda doc: doc["skill"].update(type="smart_home"), "dialog"),
        (lambda doc: doc["skill"].update(name=""), "name"),
        (lambda doc: doc["skill"].update(activation_name=""), "activation_name"),
        (lambda doc: doc.update(webhook={"method": "GET", "url": "x"}), "POST"),
        (lambda doc: doc["webhook"].update(url="https://example.com/"), "/alice"),
        (lambda doc: doc.update(example_prompts={}), "example_prompts.ru"),
        (lambda doc: doc.update(intents=[]), "misses intents"),
        (lambda doc: doc.update(devices="nope"), "devices"),
    ],
)
def test_validate_model_catches_a_broken_document(mutate, fragment):
    document = model_document(Settings())
    mutate(document)
    problems = validate_model(document)
    assert any(fragment in problem for problem in problems), problems


def test_validate_model_rejects_a_non_object():
    assert validate_model([]) == ["model must be a JSON object"]


def test_the_model_states_the_clean_room_and_no_interaction_model_facts():
    document = model_document(Settings())
    notes = " ".join(document["notes"])
    assert "no interaction-model JSON" in notes
    assert "one argument" in notes
