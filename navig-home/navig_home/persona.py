"""The persona layer — how the house talks when something changes.

``~/.navig/home/persona.yaml`` holds the voice of the ``watch --announce`` loop. The file is
optional: built-in lines keep the house alive out of the box, and a file overrides them event
by event::

    version: 1
    name: Home
    lines:
      vacuum_started:
        - "{name} is off cleaning — give it room."
        - "Cleaning started. Mind your feet."
      vacuum_docked: ["{name} is back on its dock."]
      climate_mode: ["{name} switched to {value}."]

Placeholders: ``{name}`` · ``{room}`` · ``{value}`` · ``{previous}`` · ``{state}``. An event
with no line is not announced — silence is a valid answer.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from navig_home import paths
from navig_home.errors import PersonaError

SCHEMA_VERSION = 1

DEFAULT_LINES: dict[str, list[str]] = {
    "light_on": ["{name} is on."],
    "light_off": ["{name} is off."],
    "switch_on": ["{name} is on."],
    "switch_off": ["{name} is off."],
    "media_on": ["{name} is on."],
    "media_off": ["{name} is off."],
    "climate_on": ["{name} is on."],
    "climate_off": ["{name} is off."],
    "climate_mode": ["{name} is now in {value} mode."],
    "climate_target": ["{name} target set to {value}°."],
    "humidifier_on": ["{name} is on."],
    "humidifier_off": ["{name} is off."],
    "vacuum_started": ["{name} has started cleaning — give it room."],
    "vacuum_paused": ["{name} paused."],
    "vacuum_docked": ["{name} is back on its dock."],
    "vacuum_stopped": ["{name} stopped."],
    "vacuum_error": ["{name} stopped with an error — it probably needs a hand."],
    "vacuum_battery_low": ["{name} is down to {value}% battery."],
    "temperature_changed": ["{name} reads {value}° now."],
    "humidity_changed": ["{name} humidity is {value}%."],
    "device_offline": ["{name} stopped answering."],
    "device_online": ["{name} is back online."],
    "device_on": ["{name} is on."],
    "device_off": ["{name} is off."],
    "washer_finished": ["{name} has finished — the laundry is ready."],
    "washer_started": ["{name} has started."],
    "washer_paused": ["{name} is paused."],
    "washer_error": ["{name} stopped with an error — check the display."],
    "dryer_finished": ["{name} has finished — the drying is done."],
    "dryer_started": ["{name} has started."],
    "dryer_paused": ["{name} is paused."],
    "dryer_error": ["{name} stopped with an error — check the filter and display."],
    "dishwasher_finished": ["{name} has finished — the dishes are clean."],
    "dishwasher_started": ["{name} has started."],
    "dishwasher_paused": ["{name} is paused."],
    "dishwasher_error": ["{name} stopped with an error — check the display."],
}

#: Fallback chain for events an operator has not written a line for.
FALLBACK_EVENTS: dict[str, str] = {
    "light_on": "device_on",
    "switch_on": "device_on",
    "media_on": "device_on",
    "climate_on": "device_on",
    "humidifier_on": "device_on",
    "light_off": "device_off",
    "switch_off": "device_off",
    "media_off": "device_off",
    "climate_off": "device_off",
    "humidifier_off": "device_off",
    "vacuum_stopped": "vacuum_docked",
}


class _Values(dict):
    def __missing__(self, key: str) -> str:  # a template may mention a value it does not get
        return ""


@dataclass
class Persona:
    name: str = "Home"
    lines: dict[str, list[str]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "events": sorted(self.lines)}


def default() -> Persona:
    return Persona(name="Home", lines={key: list(value) for key, value in DEFAULT_LINES.items()})


def load(path: Path | None = None) -> Persona:
    """Defaults, overridden by the operator's file. A missing file is not an error."""
    target = Path(path) if path is not None else paths.persona_path()
    persona = default()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return persona
    except OSError as exc:
        raise PersonaError(f"could not read the persona at {target}: {exc}",
                           "check the file's permissions") from exc
    if not text.strip():
        return persona
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PersonaError(
            f"the persona at {target} is not valid YAML: {str(exc)[:200]}",
            f"fix {target} by hand",
        ) from exc
    if data is None:
        return persona
    if not isinstance(data, dict):
        raise PersonaError(f"the persona at {target} must be a mapping")
    name = str(data.get("name") or persona.name)
    raw_lines = data.get("lines")
    if raw_lines is None:
        return Persona(name=name, lines=persona.lines)
    if not isinstance(raw_lines, dict):
        raise PersonaError(f"the persona at {target}: `lines` must be a mapping",
                           "e.g. lines: {vacuum_started: ['{name} is cleaning.']}")
    for event, value in raw_lines.items():
        key = str(event).strip()
        if not key:
            continue
        if isinstance(value, str):
            entries = [value]
        elif isinstance(value, list):
            entries = [str(entry) for entry in value if str(entry).strip()]
        else:
            raise PersonaError(
                f"the persona at {target}: line for {key!r} must be a string or a list",
                "e.g. vacuum_started: ['{name} is cleaning.']",
            )
        if not entries:
            persona.lines.pop(key, None)
            continue
        persona.lines[key] = entries
    return Persona(name=name, lines=persona.lines)


def render(template: str, **values: Any) -> str:
    try:
        return str(template).format_map(_Values({k: "" if v is None else v
                                                 for k, v in values.items()}))
    except (KeyError, IndexError, ValueError):
        return str(template)


def line(persona: Persona, event: str, *, rng: random.Random | None = None,
         **values: Any) -> str:
    """Pick and render one line for an event; "" means "do not announce this"."""
    templates = persona.lines.get(event)
    if not templates:
        fallback = FALLBACK_EVENTS.get(event)
        templates = persona.lines.get(fallback) if fallback else None
    if not templates:
        return ""
    chosen = (rng or random).choice(templates)
    return render(chosen, **values).strip()
