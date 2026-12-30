"""The control vocabulary — parse what the operator typed, then dispatch to a provider.

One normalized command shape is shared by ``navig home set``, the ``climate`` verb, scenes
and the watch loop, so capability checks and error messages are identical everywhere::

    {"brightness": 40, "color": "#ff8800", "color_temp": 2700,
     "target_temp": 22.0, "mode": "cool", "fan": "auto",
     "humidity": 55, "dp": {"1": true}}

Nothing here talks to a network directly — providers do, and a missing capability is
refused *before* a packet is sent.
"""

from __future__ import annotations

from typing import Any

import navig_home.providers as _providers
from navig_home.errors import HomeError, UsageError
from navig_home.providers import base

#: What the operator may type → the normalized key it sets.
SET_KEYS: dict[str, str] = {
    "power": "power",
    "brightness": "brightness",
    "color": "color",
    "colour": "color",
    "temp": "color_temp",
    "color_temp": "color_temp",
    "colour_temp": "color_temp",
    "target_temp": "target_temp",
    "mode": "mode",
    "fan": "fan",
    "fan_speed": "fan",
    "speed": "fan",
    "humidity": "humidity",
    "oscillate": "oscillate",
    "volume": "volume",
    "media": "media",
    "app": "app",
}

#: Normalized key → the inventory capability it needs.
KEY_CAPABILITY: dict[str, str] = {
    "power": "power",
    "brightness": "brightness",
    "color": "color",
    "color_temp": "color_temp",
    "target_temp": "target_temp",
    "mode": "mode",
    "fan": "fan",
    "humidity": "humidity",
    "oscillate": "fan",
    "volume": "volume",
    "media": "media",
    "app": "media",
    "dp": "dp",
}

_BOOL_VALUES = {"on": True, "true": True, "yes": True, "1": True,
                "off": False, "false": False, "no": False, "0": False}

MEDIA_ACTIONS = ("play", "pause", "stop", "next", "previous", "home", "back", "mute")
VACUUM_ACTIONS = ("start", "pause", "stop", "dock", "spot", "locate")
CLIMATE_ACTIONS = ("temp", "mode", "fan")


def _number(raw: str, label: str, *, integral: bool = False) -> float | int:
    try:
        number = float(raw)
    except (TypeError, ValueError) as exc:
        raise UsageError(f"{label} must be a number, got {raw!r}",
                         f"e.g. {label}=40") from exc
    if integral:
        if number != int(number):
            raise UsageError(f"{label} must be a whole number, got {raw!r}")
        return int(number)
    return number


def _bounded(raw: str, label: str, low: float, high: float, *, integral: bool = True) -> Any:
    number = _number(raw, label, integral=integral)
    if not low <= float(number) <= high:
        raise UsageError(f"{label} must be between {int(low)} and {int(high)}, got {number}",
                         "adjust the value; it is clamped nowhere so a typo cannot surprise you")
    return number


def _parse_dp_value(raw: str) -> Any:
    lowered = raw.strip().lower()
    if lowered in _BOOL_VALUES:
        return _BOOL_VALUES[lowered]
    for convert in (int, float):
        try:
            return convert(raw)
        except (TypeError, ValueError):
            continue
    return raw


def parse_assignments(pairs: list[str]) -> dict[str, Any]:
    """``["brightness=40", "color=#ff8800", "dp.1=true"]`` → the normalized command dict."""
    if not pairs:
        raise UsageError("nothing to set",
                         'pass key=value pairs, e.g. brightness=40 color="#ff8800"')
    command: dict[str, Any] = {}
    for pair in pairs:
        if "=" not in pair:
            raise UsageError(f"{pair!r} is not key=value",
                             'e.g. brightness=40, color="#ff8800", target_temp=22')
        raw_key, _, raw_value = pair.partition("=")
        key = raw_key.strip().lower()
        value = raw_value.strip()
        if not key or not value:
            raise UsageError(f"{pair!r} is missing a key or a value",
                             "e.g. brightness=40")
        if key.startswith("dp."):
            datapoint = key[3:].strip()
            if not datapoint.isdigit():
                raise UsageError(f"{pair!r}: dp must be a datapoint number",
                                 "e.g. dp.1=true")
            command.setdefault("dp", {})[datapoint] = _parse_dp_value(value)
            continue
        normalized = SET_KEYS.get(key)
        if normalized is None:
            raise UsageError(
                f"unknown setting {key!r}",
                "supported: " + ", ".join(sorted(SET_KEYS) + ["dp.<n>"]),
            )
        if normalized == "power":
            command["power"] = _parse_bool(value, "power")
        elif normalized == "brightness":
            command["brightness"] = _bounded(value, "brightness", 0, 100)
        elif normalized == "color":
            try:
                base.parse_hex_color(value)
            except ValueError as exc:
                raise UsageError(str(exc), "use #rrggbb, e.g. #ff8800") from exc
            command["color"] = value if value.startswith("#") else f"#{value}"
        elif normalized == "color_temp":
            command["color_temp"] = _bounded(value, "colour temperature (K)", 1000, 12000)
        elif normalized == "target_temp":
            command["target_temp"] = round(float(_bounded(value, "target_temp", 0, 50,
                                                          integral=False)), 1)
        elif normalized == "humidity":
            command["humidity"] = _bounded(value, "humidity", 0, 100)
        elif normalized == "volume":
            command["volume"] = _bounded(value, "volume", 0.0, 1.0, integral=False)
        elif normalized == "oscillate":
            command["oscillate"] = _parse_bool(value, "oscillate")
        elif normalized == "media":
            if value.lower() not in MEDIA_ACTIONS:
                raise UsageError(f"unknown media action {value!r}",
                                 f"one of: {', '.join(MEDIA_ACTIONS)}")
            command["media"] = value.lower()
        else:  # mode, fan, app
            command[normalized] = value
    return command


def _parse_bool(raw: str, label: str) -> bool:
    lowered = raw.strip().lower()
    if lowered not in _BOOL_VALUES:
        raise UsageError(f"{label} must be on/off, got {raw!r}", "e.g. power=on")
    return _BOOL_VALUES[lowered]


def check_capabilities(device: Any, command: dict[str, Any]) -> list[str]:
    """Refuse a command the inventory says this device cannot do (before any I/O)."""
    declared = {str(capability) for capability in (getattr(device, "capabilities", []) or [])}
    missing: list[str] = []
    for key in command:
        required = KEY_CAPABILITY.get(key)
        if required is None:
            raise UsageError(f"cannot set {key!r}", "this is a bug — report it")
        if required == "dp" and getattr(device, "provider", "") == "tuya":
            continue  # the raw-DP escape hatch is intentionally permissive on Tuya
        if required not in declared:
            missing.append(required)
    if missing:
        unique = sorted(set(missing))
        raise UsageError(
            f"{getattr(device, 'id', '?')!r} is not declared with "
            f"{', '.join(unique)}",
            "the inventory says what this device can do — add the capability, e.g. "
            f"`navig home add ... --id {getattr(device, 'id', '?')} --replace "
            f"--capability {' --capability '.join(unique)}`, or pick the right device",
        )
    return sorted(set(command))


def _wrap(device: Any, action: str, result: dict[str, Any],
          command: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": True,
        "device": getattr(device, "id", ""),
        "name": getattr(device, "name", ""),
        "provider": getattr(device, "provider", ""),
        "action": action,
        "result": result,
    }
    if command is not None:
        payload["command"] = command
    return payload


def settings(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    """``set`` — validate against the inventory, then hand the command to the provider."""
    check_capabilities(device, command)
    result = _providers.apply(device, command)
    return _wrap(device, "set", result, command)


def power(device: Any, on: bool) -> dict[str, Any]:
    if "power" not in {str(c) for c in (getattr(device, "capabilities", []) or [])}:
        raise UsageError(
            f"{getattr(device, 'id', '?')!r} is not declared with power",
            "add it to the inventory's capabilities, or use `navig home set` for the "
            "attributes this device does expose",
        )
    return _wrap(device, "on" if on else "off", _providers.power(device, on))


def toggle(device: Any) -> dict[str, Any]:
    return _wrap(device, "toggle", _providers.toggle(device))


def vacuum(device: Any, action: str) -> dict[str, Any]:
    wanted = str(action or "").strip().lower()
    if wanted not in VACUUM_ACTIONS:
        raise UsageError(f"unknown vacuum action {action!r}",
                         f"one of: {', '.join(VACUUM_ACTIONS)}")
    declared = {str(capability) for capability in (getattr(device, "capabilities", []) or [])}
    if "vacuum" not in declared:
        raise UsageError(
            f"{getattr(device, 'id', '?')!r} is not declared with the vacuum capability",
            "add it to the inventory's capabilities if this really is a vacuum, e.g. "
            "`navig home add ... --id <id> --replace --capability vacuum`",
        )
    return _wrap(device, wanted, _providers.vacuum_action(device, wanted))


def climate(device: Any, action: str, value: str) -> dict[str, Any]:
    """``climate <id> temp|mode|fan <value>`` — one field at a time, same dispatch as set."""
    wanted = str(action or "").strip().lower()
    if wanted not in CLIMATE_ACTIONS:
        raise UsageError(f"unknown climate action {action!r}",
                         f"one of: {', '.join(CLIMATE_ACTIONS)}")
    if str(getattr(device, "kind", "")) not in ("climate", "humidifier"):
        raise UsageError(
            f"{getattr(device, 'id', '?')!r} is a {getattr(device, 'kind', 'device')}, "
            "not climate equipment",
            "use `navig home list` to find the climate device",
        )
    if wanted == "temp":
        command = {"target_temp": round(float(_bounded(value, "temperature", 0, 50,
                                                       integral=False)), 1)}
    elif wanted == "mode":
        command = {"mode": str(value).strip()}
    else:
        command = {"fan": str(value).strip()}
    if not command.get(wanted if wanted != "temp" else "target_temp"):
        raise UsageError(f"{wanted} needs a value", f"e.g. navig home climate <id> {wanted} auto")
    check_capabilities(device, command)
    result = _providers.apply(device, command)
    return _wrap(device, f"climate:{wanted}", result, command)


def snapshot(device: Any) -> dict[str, Any]:
    """Read one device without letting a provider failure take the whole status down."""
    payload: dict[str, Any] = {
        "device": getattr(device, "id", ""),
        "name": getattr(device, "name", ""),
        "room": getattr(device, "room", ""),
        "kind": getattr(device, "kind", ""),
        "provider": getattr(device, "provider", ""),
        "ok": False,
        "ready": False,
    }
    provider_module = _providers.provider_for(device)
    try:
        readiness_state = provider_module.ready()
    except Exception as exc:  # noqa: BLE001 - never let one device break the table
        payload.update(error=f"readiness check failed: {exc}", hint="report this bug")
        return payload
    payload["ready"] = readiness_state.ready
    if not readiness_state.ready:
        payload.update(error=f"{readiness_state.detail}", hint=readiness_state.hint)
        return payload
    try:
        state = _providers.state(device)
    except HomeError as exc:
        payload.update(error=str(exc), hint=exc.hint)
        return payload
    payload.update(ok=True, state=state, power=state.get("power", "unknown"),
                   online=state.get("online"))
    return payload
