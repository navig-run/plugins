"""Lefant — a Tuya-OEM robot vacuum with the validated M210 Pro Omni datapoint profile.

The owner's Lefant is a Tuya/ThingClips device (Lefant app, Tuya 3.5). There is no
Valetudo and no Lefant cloud API here: the honest route is the Tuya local protocol
(``tinytuya`` + the device's local key), which the ``tuya`` provider already implements.
This module is the thin Lefant layer on top:

* it **recognises** Lefant devices during discovery/import and points at the Tuya route;
* it carries the validated DP profile for the **M210 Pro Omni** family:

  ====  =====================  ==========================================
  DP    function               NAVIG action
  ====  =====================  ==========================================
  1     power_go               start (``smart``) / stop-and-charge
  2     pause                  pause / stop
  3     return-to-dock         dock
  9     suction                fan: gentle | normal | strong
  23    battery                state: battery %
  27    locate                 locate
  ====  =====================  ==========================================

* it **gates by model**: a device with a model outside the validated prefix is refused
  for actions (raw ``dp.<n>`` writes stay available) instead of guessing a datapoint and
  sending it to a real robot.

The local key comes from the owner's Tuya project (``navig home connect tuya``) and lives in
the NAVIG vault, never in the inventory.
"""

from __future__ import annotations

from typing import Any

from navig_home.errors import NotConfigured
from navig_home.providers import tuya
from navig_home.providers.base import ProviderError, Readiness

#: Validated DP profile (M210 Pro Omni / Lefant app, Tuya 3.5).
DP = {
    "power_go": "1",
    "pause": "2",
    "dock": "3",
    "suction": "9",
    "battery": "23",
    "locate": "27",
}
SUCTION_VALUES = {"low": "gentle", "gentle": "gentle", "medium": "normal",
                  "normal": "normal", "high": "strong", "strong": "strong"}
#: Model prefixes validated with this profile; anything else is "unverified" for actions.
VALIDATED_MODELS = ("M210", "M213")
#: Other Lefant model families we can *recognise* but do not claim DP compatibility for.
KNOWN_FAMILIES = ("M501", "M520", "T700", "T800", "F1", "M2")

_TUYA_HINT = (
    'install the optional extra: pip install "navig-home[tuya]" — then use the Tuya '
    "provider fields: --dev-id <id> --address <ip> --token-env <VARIABLE>"
)
_KEY_HINT = (
    "the Tuya local key is device-specific: `navig home connect tuya` reads it when the "
    "robot is in the Smart Life app. A robot that is only in the Lefant app works through "
    "Alexa instead: `navig home connect alexa`"
)


def ready() -> Readiness:
    state = tuya.ready()
    if state.ready:
        return Readiness(
            "lefant", True,
            "Tuya-OEM robot — validated M210 Pro Omni DP profile (1/2/3/9/23/27)", "")
    return Readiness(
        "lefant", False,
        f"Lefant uses the Tuya local protocol; the Tuya provider is not ready "
        f"({state.detail})",
        _TUYA_HINT,
    )


def recognise(*, hostname: str = "", vendor: str = "", model: str = "") -> bool:
    """Does this scan/lease row look like a Lefant robot? (suggestion only)"""
    text = f"{hostname} {vendor} {model}".lower()
    if "lefant" in text or "thingclips" in text:
        return True
    return any(prefix.lower() in text for prefix in VALIDATED_MODELS + KNOWN_FAMILIES)


def model_supported(model: str) -> bool:
    """Is this model in the validated family? Empty model = unverified, not refused."""
    text = str(model or "").strip().upper()
    if not text:
        return True
    return any(text.startswith(prefix) for prefix in VALIDATED_MODELS)


def _ensure_fields(device: Any) -> None:
    missing = [name for name, value in (("dev_id", getattr(device, "dev_id", "")),
                                        ("address", getattr(device, "address", "")))
               if not str(value or "").strip()]
    if missing:
        raise NotConfigured(
            f"Lefant device {getattr(device, 'id', '?')!r} is not configured for the "
            f"Tuya protocol (missing: {', '.join(missing)})",
            "convert it with `navig home add <name> --id "
            f"{getattr(device, 'id', '?')} --replace --provider lefant --dev-id <id> "
            "--address <ip> --token-env <VARIABLE> --capability power --capability "
            "vacuum --capability fan`",
        )


def _gate_model(device: Any) -> str:
    """Refuse guessed DP writes on an unvalidated model (raw dp stays available)."""
    model = str(getattr(device, "model", "") or "").strip()
    if model_supported(model):
        return model
    raise NotConfigured(
        f"model {model!r} is not in the validated Lefant profile "
        f"({', '.join(VALIDATED_MODELS)}…)",
        "NAVIG will not guess a datapoint for a real robot. Verified for M210 Pro Omni; "
        "for this model send raw values instead: `navig home set <id> dp.1=smart` "
        "(check the model's Tuya DP map first), or use --provider tuya with its own dps map",
    )


def _write(device: Any, datapoint: str, value: Any) -> dict[str, Any]:
    _ensure_fields(device)
    result = tuya.apply(device, {"dp": {datapoint: value}})
    return {**result, "provider": "lefant", "via": "tuya", "dp": datapoint}


def _read(device: Any) -> dict[str, Any]:
    _ensure_fields(device)
    return tuya.read_dps(device)


def state(device: Any) -> dict[str, Any]:
    dps = _read(device)
    power_go = dps.get(DP["power_go"])
    if isinstance(power_go, bool):
        power = "on" if power_go else "off"
    elif isinstance(power_go, str) and power_go.lower() in ("off", "pause", "chargego"):
        power = "off" if power_go.lower() in ("off", "pause") else "on"
    elif power_go is None:
        power = "unknown"
    else:
        power = "on"
    attributes: dict[str, Any] = {"profile": "lefant-m210-pro-omni"}
    battery = dps.get(DP["battery"])
    if isinstance(battery, (int, float)):
        attributes["battery"] = int(battery)
    suction = dps.get(DP["suction"])
    if suction is not None:
        attributes["fan"] = suction
        attributes["suction"] = suction
    paused = bool(dps.get(DP["pause"])) if DP["pause"] in dps else False
    if paused:
        attributes["paused"] = True
    model = str(getattr(device, "model", "") or "")
    if model:
        attributes["model"] = model
    attributes["dp_profile_verified"] = model_supported(model) and bool(model)
    return {"power": power, "state": power, "online": True, "attributes": attributes}


def power(device: Any, on: bool) -> dict[str, Any]:
    """On = start cleaning; off = pause (the profile has no hard power-off)."""
    _gate_model(device)
    result = _write(device, DP["power_go"], "smart") if on else \
        _write(device, DP["pause"], True)
    return {**result, "power": "on" if on else "off",
            "note": "off pauses the robot; it still docks on its schedule" if not on else ""}


def toggle(device: Any) -> dict[str, Any]:
    current = state(device)["power"]
    if current == "unknown":
        raise ProviderError(
            f"cannot toggle {getattr(device, 'id', '?')!r}: the Tuya state has no power "
            "datapoint",
            "use `navig home vacuum <id> start|pause|dock` explicitly")
    return power(device, current != "on")


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    _gate_model(device)
    sent: list[dict[str, Any]] = []
    unsupported = sorted(set(command) - {"power", "fan", "dp"})
    if unsupported:
        raise ProviderError(
            f"the Lefant profile cannot set: {', '.join(unsupported)}",
            "supported: power, fan (gentle/normal/strong), dp.<n> (raw datapoint)")
    if "power" in command:
        sent.append(_write(device, DP["power_go"] if command["power"] else DP["pause"],
                           "smart" if command["power"] else True))
    if "fan" in command:
        wanted = str(command["fan"]).strip().lower()
        value = SUCTION_VALUES.get(wanted, wanted)
        if value not in ("gentle", "normal", "strong"):
            raise ProviderError(
                f"suction {command['fan']!r} is not one of gentle/normal/strong")
        sent.append(_write(device, DP["suction"], value))
    if "dp" in command:
        for datapoint, value in dict(command["dp"]).items():
            sent.append(_write(device, str(datapoint), value))
    if not sent:
        raise ProviderError("nothing to set", "e.g. `navig home vacuum <id> start`")
    return {"provider": "lefant", "via": "tuya", "sent": sent}


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    wanted = str(action or "").strip().lower()
    _gate_model(device)
    if wanted == "start":
        return {**_write(device, DP["power_go"], "smart"), "action": "start"}
    if wanted in ("pause", "stop"):
        return {**_write(device, DP["pause"], True), "action": wanted,
                "note": "" if wanted == "pause" else "stop pauses; the profile has no hard stop"}
    if wanted == "dock":
        return {**_write(device, DP["dock"], True), "action": "dock"}
    if wanted == "locate":
        return {**_write(device, DP["locate"], True), "action": "locate"}
    if wanted == "spot":
        raise ProviderError(
            "the validated Lefant profile has no spot-clean datapoint",
            "start a full clean instead, or send the model's raw DP: "
            f"`navig home set {getattr(device, 'id', '?')} dp.<n>=<value>`")
    raise ProviderError(f"unknown vacuum action {action!r}",
                        "start|pause|stop|dock|locate (spot is not in this profile)")


def read_key_hint(device: Any) -> str:
    """The hint shown when the Tuya local key is missing or refused."""
    _ensure_fields(device)
    return _KEY_HINT
