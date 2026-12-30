"""Alexa request handling: a fixed dispatch table, no dynamic command construction.

``SkillHandler.handle()`` accepts the parsed Alexa request body and returns the
response envelope. Request types: ``LaunchRequest``, ``IntentRequest``,
``SessionEndedRequest`` and ``CanFulfillIntentRequest``. Intents come from
:mod:`navig_alexa.intents` and are dispatched through a table built once per
handler — a request can only select a handler that was compiled in, and any
unknown intent name goes to the fallback intent rather than being interpreted.

Slot values are validated here (device text is a single argv element downstream;
numbers are parsed and clamped; vacuum actions are mapped to a fixed vocabulary).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Callable

from navig_alexa import responses
from navig_alexa.answer import answer_to_response
from navig_alexa.backend import Backend, Outcome
from navig_alexa.config import Settings
from navig_alexa.intents import (
    INTENT_NAMES,
    SPEC_BY_NAME,
    VACUUM_ACTIONS,
    normalise_vacuum_action,
)

_log = logging.getLogger(__name__)

IntentHandler = Callable[[dict[str, str]], dict[str, Any]]

#: Read-only AskNavig phrases → Backend.ask() action. Anything absent is refused.
ASK_WHITELIST: dict[str, str] = {
    "status": "status",
    "home status": "status",
    "check status": "status",
    "check the status": "status",
    "check the house": "status",
    "check on the house": "status",
    "how is the house": "status",
    "how is home": "status",
    "lights": "lights",
    "lights status": "lights",
    "tv": "tv",
    "tv status": "tv",
    "devices": "devices",
    "list devices": "devices",
    "what devices": "devices",
    "scan": "scan",
    "scan the network": "scan",
    "scan the house": "scan",
    "providers": "providers",
    "providers status": "providers",
}

ASK_REFUSAL = (
    "I can check status, list devices, scan the network, or check providers. "
    "I can't run arbitrary commands by voice."
)

HELP_TEXT = (
    "I can turn devices on, off or toggle them, set a light's brightness or colour "
    "temperature, start or dock the vacuum, read the home status and the brief. "
    "For example: turn on the desk lamp, or set the office light to 40 percent."
)

_GREETING = (
    "NAVIG is ready. Ask me to turn a device on or off, check the house status, "
    "or run the vacuum."
)


def _slots(intent: dict[str, Any]) -> dict[str, str]:
    """Alexa's slot object ({name: {value: …}}) → {name: text}."""
    raw = intent.get("slots")
    out: dict[str, str] = {}
    if not isinstance(raw, dict):
        return out
    for name, payload in raw.items():
        if not isinstance(name, str) or not isinstance(payload, dict):
            continue
        value = payload.get("value")
        if isinstance(value, str) and value.strip():
            out[name] = " ".join(value.split())
    return out


def parse_value(raw: str) -> tuple[str, int] | None:
    """Parse the SetValue slot: brightness 0–100, or colour temperature 2000–9000 K."""
    text = " ".join(str(raw or "").lower().split()).strip(" .,!?%")
    for suffix in ("percent", "per cent", "kelvin", "k"):
        if text.endswith(suffix):
            text = text[: -len(suffix)].strip()
    try:
        number = int(float(text))
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    if number <= 100:
        return ("brightness", number)
    if number > 9000:
        return ("temperature", 9000)
    if number >= 2000:
        return ("temperature", number)
    return None


def _normalise_phrase(text: str) -> str:
    phrase = " ".join(str(text or "").lower().split()).strip(" .,!?;:\"'")
    for prefix in ("please ", "to ", "the "):
        if phrase.startswith(prefix):
            phrase = phrase[len(prefix):]
    return phrase


class SkillHandler:
    """Turns one parsed Alexa request into one response envelope."""

    def __init__(
        self,
        *,
        backend: Backend | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or (backend.settings if backend is not None else Settings.load())
        self.backend = backend or Backend(settings=self.settings)
        # The fixed dispatch table. Built from the declaration, never from input.
        self._dispatch: dict[str, IntentHandler] = {
            "DeviceOnIntent": self._device_on,
            "DeviceOffIntent": self._device_off,
            "DeviceToggleIntent": self._device_toggle,
            "SetValueIntent": self._set_value,
            "VacuumIntent": self._vacuum,
            "StatusIntent": self._status,
            "BriefIntent": self._brief,
            "AskNavigIntent": self._ask_navig,
            "AMAZON.HelpIntent": self._help,
            "AMAZON.StopIntent": self._stop,
            "AMAZON.CancelIntent": self._cancel,
            "AMAZON.FallbackIntent": self._fallback,
        }

    # ── entry point ─────────────────────────────────────────────────────────

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        """Dispatch one Alexa request body."""
        if not isinstance(request, dict):
            return responses.response("Sorry, I didn't understand that request.")
        body = request.get("request")
        if not isinstance(body, dict):
            return responses.response("Sorry, I didn't understand that request.")
        request_type = body.get("type")
        if request_type == "LaunchRequest":
            return self._launch()
        if request_type == "IntentRequest":
            return self._intent(body)
        if request_type == "SessionEndedRequest":
            return responses.empty()
        if request_type == "CanFulfillIntentRequest":
            return self._can_fulfill(body)
        _log.info("unsupported Alexa request type %r", request_type)
        return responses.response("Sorry, I can't handle that request yet.")

    # ── request types ───────────────────────────────────────────────────────

    def _launch(self) -> dict[str, Any]:
        return responses.ask(_GREETING, reprompt="What would you like me to do?")

    def _intent(self, body: dict[str, Any]) -> dict[str, Any]:
        intent = body.get("intent")
        if not isinstance(intent, dict):
            return self._fallback({})
        name = intent.get("name")
        handler = self._dispatch.get(name) if isinstance(name, str) else None
        if handler is None:
            _log.info("unknown intent %r → fallback", name)
            return self._fallback(_slots(intent))
        return handler(_slots(intent))

    def _can_fulfill(self, body: dict[str, Any]) -> dict[str, Any]:
        intent = body.get("intent")
        if not isinstance(intent, dict):
            return responses.can_fulfill_response("NO", {})
        name = intent.get("name")
        spec = SPEC_BY_NAME.get(name) if isinstance(name, str) else None
        slots = intent.get("slots")
        requested = slots if isinstance(slots, dict) else {}
        answers: dict[str, dict[str, str]] = {}
        if spec is None or not spec.samples:
            for slot_name in requested:
                answers[str(slot_name)] = {"canUnderstand": "NO", "canFulfill": "NO"}
            return responses.can_fulfill_response("NO", answers)
        overall = "YES"
        declared = {slot.name: slot for slot in spec.slots}
        for slot_name, payload in requested.items():
            slot = declared.get(slot_name)
            value = ""
            if isinstance(payload, dict) and isinstance(payload.get("value"), str):
                value = payload["value"].strip()
            if slot is None:
                answers[slot_name] = {"canUnderstand": "NO", "canFulfill": "NO"}
                overall = "NO"
            elif slot.type == "VACUUM_ACTION":
                understood = bool(normalise_vacuum_action(value)) if value else True
                answers[slot_name] = {
                    "canUnderstand": "YES",
                    "canFulfill": "YES" if understood else "NO",
                }
                if not understood:
                    overall = "NO"
            elif slot.type == "AMAZON.NUMBER":
                understood = not value or _looks_numeric(value)
                answers[slot_name] = {
                    "canUnderstand": "YES",
                    "canFulfill": "YES" if understood else "NO",
                }
                if not understood:
                    overall = "NO"
            else:
                # A device or free-text query: understood, resolution happens at request time.
                answers[slot_name] = {"canUnderstand": "YES", "canFulfill": "MAYBE"}
        return responses.can_fulfill_response(overall, answers)

    # ── intent handlers ─────────────────────────────────────────────────────

    def _device_on(self, slots: dict[str, str]) -> dict[str, Any]:
        return self._device_action("on", slots)

    def _device_off(self, slots: dict[str, str]) -> dict[str, Any]:
        return self._device_action("off", slots)

    def _device_toggle(self, slots: dict[str, str]) -> dict[str, Any]:
        return self._device_action("toggle", slots)

    def _device_action(self, action: str, slots: dict[str, str]) -> dict[str, Any]:
        device = slots.get("device", "").strip()
        if not device:
            return responses.ask(
                "Which device?", reprompt="Say the name of the device, for example the desk lamp."
            )
        return self._respond(self.backend.device(action, device))

    def _set_value(self, slots: dict[str, str]) -> dict[str, Any]:
        device = slots.get("device", "").strip()
        if not device:
            return responses.ask(
                "Which device?", reprompt="Say the device name and the value, for example desk lamp 40."
            )
        parsed = parse_value(slots.get("value", ""))
        if parsed is None:
            return responses.ask(
                f"I can set brightness from 0 to 100, or colour temperature from 2000 to "
                f"9000 kelvin. What should I set the {device} to?",
                reprompt=f"What value should I set the {device} to?",
            )
        kind, number = parsed
        assignment = f"brightness={number}" if kind == "brightness" else f"temp={number}"
        return self._respond(self.backend.set_value(device, assignment))

    def _vacuum(self, slots: dict[str, str]) -> dict[str, Any]:
        raw_action = slots.get("action", "").strip()
        if not raw_action:
            return responses.ask(
                "Do you want me to start, pause, stop, dock or spot clean the vacuum?",
                reprompt="Start, pause, stop, dock or spot clean?",
            )
        action = normalise_vacuum_action(raw_action)
        if action not in VACUUM_ACTIONS:
            return responses.response(
                f"I don't know how to {raw_action} the vacuum. "
                "I can start, pause, stop, dock, spot clean or locate it."
            )
        return self._respond(self.backend.vacuum(action, slots.get("device", "").strip()))

    def _status(self, slots: dict[str, str]) -> dict[str, Any]:
        return self._respond(self.backend.status())

    def _brief(self, slots: dict[str, str]) -> dict[str, Any]:
        return self._respond(self.backend.brief())

    def _ask_navig(self, slots: dict[str, str]) -> dict[str, Any]:
        query = slots.get("query", "").strip()
        action = ASK_WHITELIST.get(_normalise_phrase(query))
        if action is None:
            _log.info("AskNavig refused a non-whitelisted query")
            return responses.ask(ASK_REFUSAL, reprompt="Try status, devices, or scan the network.")
        return self._respond(self.backend.ask(action))

    def _help(self, slots: dict[str, str]) -> dict[str, Any]:
        return responses.ask(HELP_TEXT, reprompt="What would you like me to do?")

    def _stop(self, slots: dict[str, str]) -> dict[str, Any]:
        return responses.response("Okay.")

    def _cancel(self, slots: dict[str, str]) -> dict[str, Any]:
        return responses.response("Okay, cancelled.")

    def _fallback(self, slots: dict[str, str]) -> dict[str, Any]:
        return responses.ask(
            "Sorry, I didn't catch that. " + HELP_TEXT,
            reprompt="Try: turn on the desk lamp, check the status, or run the vacuum.",
        )

    # ── response shaping ────────────────────────────────────────────────────

    def _respond(self, outcome: Outcome) -> dict[str, Any]:
        # One renderer for every surface: a router Answer is rendered by
        # navig_alexa.answer; the pre-router Outcome path stays as the fallback.
        answer = getattr(outcome, "answer", None)
        if isinstance(answer, Mapping):
            return answer_to_response(answer)
        card = responses.card(outcome.title or "NAVIG", outcome.detail or outcome.speech)
        return responses.response(outcome.speech, simple_card=card, should_end_session=True)


def _looks_numeric(raw: str) -> bool:
    text = raw.strip().rstrip("%")
    try:
        float(text)
    except ValueError:
        return False
    return True


def declared_intents() -> tuple[str, ...]:
    """The intents the dispatch table must cover (used by tests and the model)."""
    return INTENT_NAMES
