"""The Alexa Interaction Model builder — JSON ready for the Developer Console.

``navig alexa model`` emits exactly what the console's JSON Editor accepts
(``interactionModel.languageModel`` with the invocation name, intents, slots,
custom slot types and sample utterances). Device names come from the home
inventory when ``navig home list --json`` can provide it; a small baseline list
keeps the model valid before any device is registered.

:func:`validate_model` is the same checks the console applies (and then some) so
a broken model fails here, with a readable reason, instead of in the browser.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from navig_alexa.intents import (
    ACTION_TYPE,
    BUILTIN_INTENTS,
    DEVICE_TYPE,
    INTENT_SPECS,
    VACUUM_ACTION_VALUES,
    IntentSpec,
)

DEVICE_BASELINE: tuple[str, ...] = (
    "desk lamp",
    "floor lamp",
    "lamp",
    "ceiling light",
    "office light",
    "living room light",
    "tv",
    "television",
    "vacuum",
    "robot vacuum",
    "air conditioner",
    "ac",
    "humidifier",
)

MAX_DEVICE_VALUES = 500
INVOCATION_RE = re.compile(r"^[a-z0-9](?:[a-z0-9 ]{0,62}[a-z0-9])?$")
RESERVED_INVOCATION_WORDS = frozenset({"alexa", "amazon", "echo", "computer"})


def _spoken_name(value: Any) -> str:
    """A device id/name as something a person can say (``light.desk_lamp`` → ``desk lamp``)."""
    text = " ".join(str(value or "").strip().lower().replace("_", " ").split())
    for char in (".", ":", "-", "/"):
        text = text.replace(char, " ")
    return " ".join(text.split())


def device_type_values(devices: Iterable[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """``DEVICE_NAME`` custom-slot values from the inventory plus the baseline names."""
    values: list[dict[str, Any]] = []
    index: dict[str, dict[str, Any]] = {}

    def add(value: str, synonyms: Iterable[str] = ()) -> None:
        spoken = _spoken_name(value)
        if not spoken:
            return
        entry = index.get(spoken)
        if entry is None:
            entry = {"name": {"value": spoken}}
            index[spoken] = entry
            values.append(entry)
        for synonym in synonyms:
            clean = _spoken_name(synonym)
            if clean and clean != spoken:
                existing = entry["name"].setdefault("synonyms", [])
                if clean not in existing:
                    existing.append(clean)

    for device in devices or []:
        if not isinstance(device, dict):
            continue
        name = str(device.get("name") or "").strip()
        room = str(device.get("room") or "").strip()
        synonyms: list[str] = []
        if room and name and not name.lower().startswith(room.lower()):
            synonyms.append(f"{room} {name}")
        if not name:
            name = str(device.get("id") or "")
        add(name, synonyms)
    for name in DEVICE_BASELINE:
        add(name)
    return values[:MAX_DEVICE_VALUES]


def action_type_values() -> list[dict[str, Any]]:
    """``VACUUM_ACTION`` custom-slot values (canonical word + spoken synonyms)."""
    return [
        {"name": {"value": action, "synonyms": list(synonyms)}}
        for action, synonyms in VACUUM_ACTION_VALUES
    ]


def _intent_object(spec: IntentSpec) -> dict[str, Any]:
    if spec.name in BUILTIN_INTENTS:
        return {"name": spec.name, "samples": []}
    intent: dict[str, Any] = {
        "name": spec.name,
        "slots": [{"name": slot.name, "type": slot.type} for slot in spec.slots],
        "samples": list(spec.samples),
    }
    return intent


def build_interaction_model(
    *,
    invocation_name: str = "navig",
    devices: Iterable[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The complete interaction model for the Alexa Developer Console."""
    language_model: dict[str, Any] = {
        "invocationName": invocation_name.strip(),
        "intents": [_intent_object(spec) for spec in INTENT_SPECS],
        "types": [
            {"name": DEVICE_TYPE, "values": device_type_values(devices)},
            {"name": ACTION_TYPE, "values": action_type_values()},
        ],
    }
    return {"interactionModel": {"languageModel": language_model}}


def _placeholders(sample: str) -> list[str]:
    return [match.group(1) for match in re.finditer(r"\{(\w+)\}", sample)]


def validate_model(model: Any) -> list[str]:
    """Return the problems with *model*; an empty list means it is publishable."""
    problems: list[str] = []
    if not isinstance(model, dict):
        return ["the interaction model must be a JSON object"]
    interaction = model.get("interactionModel")
    if not isinstance(interaction, dict):
        return ["interactionModel must be an object"]
    language = interaction.get("languageModel")
    if not isinstance(language, dict):
        return ["interactionModel.languageModel must be an object"]

    invocation = language.get("invocationName")
    if not isinstance(invocation, str) or not invocation.strip():
        problems.append("languageModel.invocationName must be a non-empty string")
    else:
        name = invocation.strip()
        if name != invocation:
            problems.append("invocationName must not have leading or trailing spaces")
        if len(name) > 64:
            problems.append("invocationName must be 64 characters or fewer")
        if not INVOCATION_RE.match(name):
            problems.append("invocationName must be lowercase letters, digits and single spaces")
        if any(word in RESERVED_INVOCATION_WORDS for word in name.split()):
            problems.append("invocationName must not contain an Amazon/Alexa wake word")

    intents = language.get("intents")
    if not isinstance(intents, list) or not intents:
        problems.append("languageModel.intents must be a non-empty list")
        intents = []
    types = language.get("types")
    if types is None:
        types = []
    if not isinstance(types, list):
        problems.append("languageModel.types must be a list")
        types = []

    type_values: dict[str, int] = {}
    for type_entry in types:
        if not isinstance(type_entry, dict) or not isinstance(type_entry.get("name"), str):
            problems.append("every custom slot type needs a name")
            continue
        name = type_entry["name"]
        values = type_entry.get("values")
        if not isinstance(values, list) or not values:
            problems.append(f"slot type {name} needs at least one value")
            type_values[name] = 0
            continue
        type_values[name] = len(values)
        for value in values:
            payload = value.get("name") if isinstance(value, dict) else None
            if not isinstance(payload, dict) or not isinstance(payload.get("value"), str):
                problems.append(f"slot type {name} has a value without a name.value string")
            elif not payload["value"].strip():
                problems.append(f"slot type {name} has an empty value")

    seen_intents: set[str] = set()
    samples_by_intent: dict[str, list[str]] = {}
    slots_by_intent: dict[str, set[str]] = {}
    for intent in intents:
        if not isinstance(intent, dict):
            problems.append("every intent must be an object")
            continue
        name = intent.get("name")
        if not isinstance(name, str) or not name:
            problems.append("every intent needs a name")
            continue
        if name in seen_intents:
            problems.append(f"intent {name} is declared twice")
            continue
        seen_intents.add(name)
        samples = intent.get("samples", [])
        if not isinstance(samples, list):
            problems.append(f"intent {name}: samples must be a list")
            samples = []
        if name in BUILTIN_INTENTS:
            samples_by_intent[name] = [str(sample) for sample in samples]
            slots_by_intent[name] = set()
            continue
        slots = intent.get("slots", [])
        if not isinstance(slots, list):
            problems.append(f"intent {name}: slots must be a list")
            slots = []
        slot_names: set[str] = set()
        for slot in slots:
            if not isinstance(slot, dict):
                problems.append(f"intent {name}: every slot must be an object")
                continue
            slot_name = slot.get("name")
            slot_type = slot.get("type")
            if not isinstance(slot_name, str) or not slot_name:
                problems.append(f"intent {name}: a slot has no name")
                continue
            if slot_name in slot_names:
                problems.append(f"intent {name}: slot {slot_name} is declared twice")
            slot_names.add(slot_name)
            if not isinstance(slot_type, str) or not slot_type:
                problems.append(f"intent {name}: slot {slot_name} has no type")
            elif not slot_type.startswith("AMAZON.") and slot_type not in type_values:
                problems.append(
                    f"intent {name}: slot {slot_name} uses undefined type {slot_type}"
                )
        if len(samples) > 300:
            problems.append(f"intent {name}: 300 sample utterances is the console maximum")
        text_samples = [sample for sample in samples if isinstance(sample, str)]
        samples_by_intent[name] = text_samples
        slots_by_intent[name] = slot_names

    for name, samples in samples_by_intent.items():
        if name in BUILTIN_INTENTS:
            continue
        for sample in samples:
            for placeholder in _placeholders(sample):
                if placeholder not in slots_by_intent.get(name, set()):
                    problems.append(
                        f"intent {name}: sample {sample!r} uses undeclared slot {placeholder}"
                    )
        for slot_name in slots_by_intent.get(name, set()):
            if not any(f"{{{slot_name}}}" in sample for sample in samples):
                problems.append(f"intent {name}: slot {slot_name} appears in no sample utterance")

    declared = set(samples_by_intent)
    for spec in INTENT_SPECS:
        if spec.name not in declared:
            problems.append(f"intent {spec.name} is missing from the model")
    return problems
