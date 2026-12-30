"""The intent surface — one declaration drives the Alexa model AND local routing.

Every intent the skill accepts is described here exactly once: its slots, the
sample utterances published to the Alexa Developer Console, and the handler key
used by :mod:`navig_alexa.handler`. The dispatch table is derived from this list,
so a voice request can never name an intent that is not declared.

Sample utterances are written with ``{slot}`` placeholders. Both the plain form
("turn on the desk lamp") and the "to …" form ("… ask NAVIG to turn on the desk
lamp") are published, because Alexa's connector handling differs between the
"ask" and "tell" invocation phrasings.
"""

from __future__ import annotations

from dataclasses import dataclass

DEVICE_TYPE = "DEVICE_NAME"
VALUE_TYPE = "AMAZON.NUMBER"
ACTION_TYPE = "VACUUM_ACTION"
QUERY_TYPE = "AMAZON.SearchQuery"

BUILTIN_INTENTS = frozenset(
    {
        "AMAZON.HelpIntent",
        "AMAZON.StopIntent",
        "AMAZON.CancelIntent",
        "AMAZON.FallbackIntent",
    }
)

#: Canonical vacuum action → the words Alexa may put in the action slot.
VACUUM_ACTION_VALUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("start", ("begin", "clean", "start cleaning", "go")),
    ("pause", ("hold", "pause cleaning")),
    ("stop", ("stop cleaning", "halt")),
    ("dock", ("go home", "return home", "return to dock")),
    ("spot", ("spot clean", "spot cleaning", "clean the spot")),
    ("locate", ("find", "find the vacuum", "where are you")),
)

VACUUM_ACTIONS: frozenset[str] = frozenset(action for action, _ in VACUUM_ACTION_VALUES)


def normalise_vacuum_action(raw: str) -> str:
    """Map a spoken action (canonical word or synonym) to its canonical value."""
    text = " ".join(str(raw or "").lower().split()).strip(" .,!?")
    if not text:
        return ""
    if text in VACUUM_ACTIONS:
        return text
    for action, synonyms in VACUUM_ACTION_VALUES:
        if text in synonyms:
            return action
    # "start cleaning the vacuum" → "start"
    first = text.split(" ", 1)[0]
    if first in VACUUM_ACTIONS:
        return first
    for action, synonyms in VACUUM_ACTION_VALUES:
        if any(text.startswith(synonym) for synonym in synonyms):
            return action
    return ""


@dataclass(frozen=True)
class SlotSpec:
    """One slot of an intent: its Alexa name and type."""

    name: str
    type: str


@dataclass(frozen=True)
class IntentSpec:
    """One intent: identity, handler key, slots, and the utterances Alexa matches."""

    name: str
    handler: str
    samples: tuple[str, ...] = ()
    slots: tuple[SlotSpec, ...] = ()


def _samples(*values: str) -> tuple[str, ...]:
    return tuple(values)


INTENT_SPECS: tuple[IntentSpec, ...] = (
    IntentSpec(
        name="DeviceOnIntent",
        handler="device_on",
        slots=(SlotSpec("device", DEVICE_TYPE),),
        samples=_samples(
            "turn on the {device}",
            "turn the {device} on",
            "switch on the {device}",
            "switch the {device} on",
            "power on the {device}",
            "to turn on the {device}",
            "to turn the {device} on",
            "to switch on the {device}",
        ),
    ),
    IntentSpec(
        name="DeviceOffIntent",
        handler="device_off",
        slots=(SlotSpec("device", DEVICE_TYPE),),
        samples=_samples(
            "turn off the {device}",
            "turn the {device} off",
            "switch off the {device}",
            "switch the {device} off",
            "power off the {device}",
            "to turn off the {device}",
            "to turn the {device} off",
            "to switch off the {device}",
        ),
    ),
    IntentSpec(
        name="DeviceToggleIntent",
        handler="device_toggle",
        slots=(SlotSpec("device", DEVICE_TYPE),),
        samples=_samples(
            "toggle the {device}",
            "toggle {device}",
            "to toggle the {device}",
            "to toggle {device}",
        ),
    ),
    IntentSpec(
        name="SetValueIntent",
        handler="set_value",
        slots=(SlotSpec("device", DEVICE_TYPE), SlotSpec("value", VALUE_TYPE)),
        samples=_samples(
            "set the {device} to {value}",
            "set the {device} brightness to {value}",
            "set the {device} to {value} percent",
            "dim the {device} to {value}",
            "brighten the {device} to {value}",
            "to set the {device} to {value}",
            "to set the {device} brightness to {value}",
        ),
    ),
    IntentSpec(
        name="VacuumIntent",
        handler="vacuum",
        slots=(SlotSpec("action", ACTION_TYPE),),
        samples=_samples(
            "{action} the vacuum",
            "{action} vacuuming",
            "{action} cleaning",
            "to {action} the vacuum",
            "to {action} vacuuming",
            "to {action} cleaning",
        ),
    ),
    IntentSpec(
        name="StatusIntent",
        handler="status",
        samples=_samples(
            "status",
            "status report",
            "home status",
            "what's the status",
            "what is the status",
            "check status",
            "check the status",
            "how is the house",
            "is everything okay",
            "to check the status",
            "to get the status",
        ),
    ),
    IntentSpec(
        name="BriefIntent",
        handler="brief",
        samples=_samples(
            "brief",
            "brief me",
            "give me the brief",
            "read the brief",
            "what's my brief",
            "what is my brief",
            "morning brief",
            "to give me the brief",
            "to read the brief",
        ),
    ),
    IntentSpec(
        name="AskNavigIntent",
        handler="ask_navig",
        slots=(SlotSpec("query", QUERY_TYPE),),
        samples=_samples(
            "to check {query}",
            "to get {query}",
            "to show {query}",
            "to run {query}",
            "to look up {query}",
            "check {query}",
            "get {query}",
            "show {query}",
            "run {query}",
            "look up {query}",
        ),
    ),
    IntentSpec(
        name="AMAZON.HelpIntent",
        handler="help",
        samples=_samples("help", "what can you do", "what can i say", "help me"),
    ),
    IntentSpec(
        name="AMAZON.StopIntent",
        handler="stop",
        samples=_samples("stop", "never mind", "that's all"),
    ),
    IntentSpec(
        name="AMAZON.CancelIntent",
        handler="cancel",
        samples=_samples("cancel", "cancel that"),
    ),
    IntentSpec(
        name="AMAZON.FallbackIntent",
        handler="fallback",
        samples=_samples(),
    ),
)

SPEC_BY_NAME: dict[str, IntentSpec] = {spec.name: spec for spec in INTENT_SPECS}
INTENT_NAMES: tuple[str, ...] = tuple(spec.name for spec in INTENT_SPECS)
SLOT_NAMES: dict[str, tuple[str, ...]] = {
    spec.name: tuple(slot.name for slot in spec.slots) for spec in INTENT_SPECS
}
