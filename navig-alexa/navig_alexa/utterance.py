"""Local utterance matcher — what ``navig alexa test "<utterance>"`` uses.

Alexa's own NLU does this in the cloud; the test command and the unit tests need
the same mapping offline, so it is derived from the exact samples published in
:mod:`navig_alexa.intents`. This is a development tool, not the security
boundary: the server always routes by the intent name Alexa sends, and unknown
names fall back.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Pattern

from navig_alexa.intents import (
    INTENT_SPECS,
    SPEC_BY_NAME,
    VACUUM_ACTION_VALUES,
    IntentSpec,
    normalise_vacuum_action,
)

#: Every word/phrase Alexa may put in the vacuum action slot, longest first so
#: "spot clean" beats "spot". Matching only the known vocabulary keeps
#: "turn on the desk lamp" out of the vacuum pattern.
_ACTION_PHRASES = sorted(
    {action for action, _ in VACUUM_ACTION_VALUES}
    | {synonym for _, synonyms in VACUUM_ACTION_VALUES for synonym in synonyms},
    key=len,
    reverse=True,
)
_ACTION_PATTERN = "(?P<action>" + "|".join(re.escape(phrase) for phrase in _ACTION_PHRASES) + ")"

#: Slot capture per declared slot type. Devices are greedy-trimmed; numbers are
#: digits; actions only match the declared vacuum vocabulary.
_SLOT_PATTERNS: dict[str, str] = {
    "device": r"(?P<device>.+?)",
    "value": r"(?P<value>\d{1,5})",
    "action": _ACTION_PATTERN,
    "query": r"(?P<query>.+?)",
}

#: Most specific intents first. The vacuum's literal "the vacuum"/"vacuuming"
#: samples must beat DeviceOn's "turn on the {device}" pattern.
_PARSER_ORDER: tuple[str, ...] = (
    "VacuumIntent",
    "SetValueIntent",
    "DeviceOffIntent",
    "DeviceOnIntent",
    "DeviceToggleIntent",
    "StatusIntent",
    "BriefIntent",
    "AskNavigIntent",
    "AMAZON.HelpIntent",
    "AMAZON.StopIntent",
    "AMAZON.CancelIntent",
)

_INVOCATION_PREFIX = re.compile(
    r"^(?:alexa[,\s]+)?(?:ask|tell)\s+navig\b[,\s]*", re.IGNORECASE
)
_TRAILING_PUNCT = " .,!?;:"


@dataclass(frozen=True)
class ParsedUtterance:
    """The intent and slot values a local utterance maps to."""

    intent: str
    slots: dict[str, str]
    sample: str = ""


def strip_invocation(utterance: str) -> str:
    """Drop "Alexa, ask NAVIG …" so both the raw and the spoken form can be tested."""
    text = " ".join(str(utterance or "").split())
    text = _INVOCATION_PREFIX.sub("", text)
    return text.strip(_TRAILING_PUNCT)


def _compile_sample(sample: str) -> Pattern[str]:
    parts: list[str] = []
    for token in re.split(r"(\{\w+\})", sample):
        match = re.fullmatch(r"\{(\w+)\}", token)
        if match:
            slot_name = match.group(1)
            parts.append(_SLOT_PATTERNS.get(slot_name, r"(?P<%s>.+?)" % slot_name))
            continue
        literal = token.strip()
        if literal:
            parts.append(re.escape(literal))
    body = r"\s+".join(parts)
    return re.compile(r"^" + body + r"[.!?]?$", re.IGNORECASE)


_COMPILED: dict[str, list[tuple[str, Pattern[str]]]] = {}
for _spec in INTENT_SPECS:
    if _spec.name not in _PARSER_ORDER:
        continue
    _entries = []
    for _sample in _spec.samples:
        try:
            _entries.append((_sample, _compile_sample(_sample)))
        except re.error:  # pragma: no cover - a malformed sample is a coding error
            continue
    # Longest literal first, so the most specific sample wins inside one intent.
    _entries.sort(key=lambda item: len(item[0]), reverse=True)
    _COMPILED[_spec.name] = _entries


def _clean_slots(spec: IntentSpec, raw: dict[str, str]) -> dict[str, str]:
    slots: dict[str, str] = {}
    for slot in spec.slots:
        value = " ".join(str(raw.get(slot.name, "")).split()).strip(_TRAILING_PUNCT)
        if slot.type == "VACUUM_ACTION":
            value = normalise_vacuum_action(value)
        slots[slot.name] = value
    return slots


def parse(utterance: str) -> ParsedUtterance | None:
    """Map a spoken utterance to an intent, or ``None`` when nothing matches."""
    text = strip_invocation(utterance)
    if not text:
        return None
    for intent_name in _PARSER_ORDER:
        spec = SPEC_BY_NAME[intent_name]
        for sample, pattern in _COMPILED.get(intent_name, []):
            match = pattern.match(text)
            if match:
                return ParsedUtterance(
                    intent=intent_name,
                    slots=_clean_slots(spec, match.groupdict()),
                    sample=sample,
                )
    return None


def describe(parsed: ParsedUtterance | None) -> str:
    """A one-line human explanation of a parse (for stderr narration)."""
    if parsed is None:
        return "no local match — the request will be sent as AMAZON.FallbackIntent"
    slots = ", ".join(f"{name}={value!r}" for name, value in parsed.slots.items())
    return f"{parsed.intent}" + (f" ({slots})" if slots else "")
