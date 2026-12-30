"""Interaction model: console-valid shape, inventory-driven device names, validator."""

from __future__ import annotations

import copy

import pytest

from navig_alexa.intents import BUILTIN_INTENTS, INTENT_SPECS, VACUUM_ACTIONS
from navig_alexa.model import (
    device_type_values,
    build_interaction_model,
    validate_model,
)


def test_the_default_model_validates():
    document = build_interaction_model()
    assert validate_model(document) == []
    language = document["interactionModel"]["languageModel"]
    assert language["invocationName"] == "navig"


def test_every_declared_intent_is_published():
    document = build_interaction_model()
    intents = document["interactionModel"]["languageModel"]["intents"]
    names = {intent["name"] for intent in intents}
    assert names == {spec.name for spec in INTENT_SPECS}


def test_builtin_intents_are_declared_without_samples():
    document = build_interaction_model()
    intents = {
        intent["name"]: intent
        for intent in document["interactionModel"]["languageModel"]["intents"]
    }
    for name in BUILTIN_INTENTS:
        assert intents[name]["samples"] == []


def test_the_device_on_intent_has_a_typed_slot_and_samples():
    document = build_interaction_model()
    intents = {
        intent["name"]: intent
        for intent in document["interactionModel"]["languageModel"]["intents"]
    }
    intent = intents["DeviceOnIntent"]
    assert intent["slots"] == [{"name": "device", "type": "DEVICE_NAME"}]
    assert all("{device}" in sample for sample in intent["samples"])
    assert "turn on the {device}" in intent["samples"]


def test_custom_slot_types_are_defined_with_values():
    document = build_interaction_model()
    types = {entry["name"]: entry for entry in document["interactionModel"]["languageModel"]["types"]}
    assert "DEVICE_NAME" in types and types["DEVICE_NAME"]["values"]
    actions = {value["name"]["value"] for value in types["VACUUM_ACTION"]["values"]}
    assert actions == set(VACUUM_ACTIONS)


def test_baseline_device_names_keep_the_model_valid_without_an_inventory():
    values = device_type_values([])
    spoken = {value["name"]["value"] for value in values}
    assert "desk lamp" in spoken
    assert "vacuum" in spoken


def test_inventory_names_are_added_with_room_synonyms():
    devices = [
        {"id": "light.desk", "name": "Desk Lamp", "room": "Office", "kind": "light"},
        {"id": "vacuum.roborock", "name": "Aspirateur", "room": "Garage", "kind": "vacuum"},
        {"id": "light.floor"},  # id-only entry still gets a usable name
        {"unexpected": "ignored"},
    ]
    values = device_type_values(devices)
    index = {value["name"]["value"]: value for value in values}
    assert "desk lamp" in index
    assert "office desk lamp" in index["desk lamp"]["name"].get("synonyms", [])
    assert "aspirateur" in index
    assert "garage aspirateur" in index["aspirateur"]["name"].get("synonyms", [])
    assert "light floor" in index


def test_device_values_are_settled_and_deduplicated():
    values = device_type_values([{"name": "Lamp"}, {"name": "lamp"}, {"name": "LAMP"}])
    spoken = [value["name"]["value"] for value in values]
    assert spoken.count("lamp") == 1


def test_the_inventory_reaches_the_generated_model():
    document = build_interaction_model(
        devices=[{"id": "light.desk", "name": "Desk Lamp", "room": "Office"}]
    )
    values = document["interactionModel"]["languageModel"]["types"][0]["values"]
    assert any(value["name"]["value"] == "desk lamp" for value in values)


def test_the_validator_rejects_an_uppercase_invocation_name():
    document = build_interaction_model(invocation_name="NAVIG")
    assert any("lowercase" in problem for problem in validate_model(document))


def test_the_validator_rejects_a_reserved_wake_word():
    document = build_interaction_model(invocation_name="alexa")
    assert any("wake word" in problem for problem in validate_model(document))


def test_the_validator_rejects_an_undefined_slot_type():
    document = build_interaction_model()
    language = document["interactionModel"]["languageModel"]
    language["types"] = [entry for entry in language["types"] if entry["name"] != "DEVICE_NAME"]
    assert any("undefined type DEVICE_NAME" in problem for problem in validate_model(document))


def test_the_validator_rejects_a_placeholder_without_a_slot():
    document = build_interaction_model()
    intents = document["interactionModel"]["languageModel"]["intents"]
    for intent in intents:
        if intent["name"] == "DeviceToggleIntent":
            intent["samples"].append("toggle the {device} in the {room}")
            break
    assert any("undeclared slot room" in problem for problem in validate_model(document))


def test_the_validator_rejects_a_slot_that_appears_in_no_sample():
    document = build_interaction_model()
    intents = document["interactionModel"]["languageModel"]["intents"]
    for intent in intents:
        if intent["name"] == "DeviceOnIntent":
            intent["samples"] = ["turn it on"]
            break
    assert any("appears in no sample" in problem for problem in validate_model(document))


def test_the_validator_rejects_an_empty_custom_type():
    document = build_interaction_model()
    language = document["interactionModel"]["languageModel"]
    for entry in language["types"]:
        if entry["name"] == "DEVICE_NAME":
            entry["values"] = []
            break
    assert any("at least one value" in problem for problem in validate_model(document))


def test_the_validator_rejects_a_duplicate_intent():
    document = build_interaction_model()
    intents = document["interactionModel"]["languageModel"]["intents"]
    intents.append(copy.deepcopy(intents[0]))
    assert any("declared twice" in problem for problem in validate_model(document))


@pytest.mark.parametrize(
    "document",
    [
        {},
        {"interactionModel": {}},
        {"interactionModel": {"languageModel": {"invocationName": "navig"}}},
    ],
)
def test_the_validator_describes_malformed_documents(document):
    assert validate_model(document)


def test_the_model_is_json_serializable():
    import json

    rendered = json.dumps(build_interaction_model(devices=[{"name": "Desk"}]))
    assert '"interactionModel"' in rendered
