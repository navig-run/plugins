"""Dreo — humidifiers (and the rest of the Dreo line) through the community ``pydreo``.

Dreo has no documented local API: control goes through the same mobile-app cloud the
Home Assistant community integration uses. ``pydreo`` (PyPI project
``pydreo-community``, imported as ``pydreo``) logs in with the owner's Dreo account,
loads every device and sends control commands over its WebSocket.

Commands need that WebSocket to be running: NAVIG starts it for the duration of one
action and stops it again, so a CLI call is self-contained. Devices are matched by the
serial number stored in the inventory's ``dev_id`` (falling back to the device name).

Credentials are account-level, not per-device, and are read from ``NAVIG_DREO_USERNAME`` /
``NAVIG_DREO_PASSWORD`` (or ``navig config dreo.username`` / ``dreo.password``) — never
from the inventory.
"""

from __future__ import annotations

import time
from typing import Any, Callable

from navig_home.errors import NotConfigured
from navig_home.providers import base
from navig_home.providers.base import ProviderError, Readiness

INSTALL_HINT = (
    'install the optional extra: pip install "navig-home[dreo]" '
    "(it brings pydreo-community) — then set NAVIG_DREO_USERNAME and NAVIG_DREO_PASSWORD"
)
CREDENTIAL_HINT = (
    "Dreo cloud control needs the account the Dreo app uses: set NAVIG_DREO_USERNAME and "
    "NAVIG_DREO_PASSWORD (or navig config dreo.username/.password). Nothing is stored in "
    "the inventory or printed"
)
FAN_LEVELS = {"low": 1, "medium": 2, "mid": 2, "high": 3}
COMMAND_SETTLE_SECONDS = 1.0


def ready() -> Readiness:
    if base.installed("pydreo"):
        return Readiness("dreo", True, "pydreo installed — Dreo cloud control", "")
    return Readiness("dreo", False, "pydreo (pydreo-community) is not installed",
                     INSTALL_HINT)


def _module() -> Any:
    return base.import_optional("pydreo", extra="dreo", package="pydreo-community",
                                purpose="Dreo cloud control")


def credentials() -> tuple[str, str]:
    username = base.credential("home/dreo/username", ("NAVIG_DREO_USERNAME", "NAVIG_DREO_EMAIL"),
                               "dreo.username").strip()
    password = base.credential("home/dreo/password", ("NAVIG_DREO_PASSWORD",),
                               "dreo.password").strip()
    if not (username and password):
        raise NotConfigured("the Dreo account credentials are not configured",
                            CREDENTIAL_HINT)
    return username, password


def region() -> str:
    value = base.env_or_config(("NAVIG_DREO_REGION",), "dreo.region").strip().upper()
    return value if value in ("EU", "NA", "AUTO") else ""


def _manager() -> Any:
    module = _module()
    username, password = credentials()
    factory = getattr(module, "PyDreo", None)
    if factory is None:  # pragma: no cover - a broken install
        raise ProviderError("the installed pydreo exposes no PyDreo class",
                            'reinstall it: pip install --force-reinstall "navig-home[dreo]"')
    manager = factory(username, password, region=region() or None)
    try:
        logged_in = manager.login()
    except Exception as exc:  # noqa: BLE001 - pydreo raises requests/transport errors
        raise ProviderError(f"the Dreo login failed: {str(exc)[:160]}",
                            CREDENTIAL_HINT) from exc
    if not logged_in:
        raise ProviderError("Dreo refused the account credentials",
                            "check NAVIG_DREO_USERNAME/NAVIG_DREO_PASSWORD; the region "
                            "may also differ (NAVIG_DREO_REGION=EU)")
    try:
        manager.load_devices()
    except Exception as exc:  # noqa: BLE001 - pydreo transport errors
        raise ProviderError(f"Dreo returned no device list: {str(exc)[:160]}",
                            CREDENTIAL_HINT) from exc
    return manager


def _find(manager: Any, device: Any) -> Any:
    devices = list(getattr(manager, "devices", []) or [])
    if not devices:
        raise ProviderError("the Dreo account has no devices",
                            "add the humidifier in the Dreo app first")
    wanted_serial = str(getattr(device, "dev_id", "") or "").strip()
    wanted_name = str(getattr(device, "name", "") or "").strip().lower()
    for candidate in devices:
        serial = str(getattr(candidate, "serial_number", "") or "")
        if wanted_serial and serial and serial == wanted_serial:
            return candidate
    for candidate in devices:
        name = str(getattr(candidate, "name", "") or "").lower()
        if wanted_name and name == wanted_name:
            return candidate
    available = ", ".join(
        f"{getattr(item, 'name', '?')} ({getattr(item, 'serial_number', '?')})"
        for item in devices[:6])
    raise NotConfigured(
        f"no Dreo device matches {getattr(device, 'id', '?')!r}",
        f"available devices: {available}. Set the serial on the inventory entry with "
        "`navig home add ... --replace --dev-id <serial>`",
    )


def _actuate(device: Any, action: Callable[[Any], Any]) -> Any:
    """Run one command over a short-lived WebSocket session."""
    manager = _manager()
    target = _find(manager, device)
    start = getattr(manager, "start_transport", None)
    stop = getattr(manager, "stop_transport", None)
    if callable(start):
        try:
            start()
        except Exception as exc:  # noqa: BLE001 - pydreo transport errors
            raise ProviderError(
                f"could not open the Dreo control channel: {str(exc)[:160]}",
                CREDENTIAL_HINT) from exc
    try:
        result = action(target)
        time.sleep(COMMAND_SETTLE_SECONDS)
        return result
    except ProviderError:
        raise
    except Exception as exc:  # noqa: BLE001 - pydreo command rejection
        raise ProviderError(
            f"Dreo rejected the command for {getattr(device, 'id', '?')!r}: "
            f"{str(exc)[:160]}",
            "check the device is online in the Dreo app; some models reject commands "
            "while off or while a schedule runs",
        ) from exc
    finally:
        if callable(stop):
            try:
                stop()
            except Exception:  # noqa: BLE001 - teardown must not mask the result
                pass


def _attr(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
    return default


def normalize_device(target: Any) -> dict[str, Any]:
    """A Dreo device object → NAVIG's normalized state shape."""
    on = _attr(target, "is_on")
    attributes: dict[str, Any] = {}
    mode = _attr(target, "mode")
    if mode:
        attributes["mode"] = str(mode)
    target_humidity = _attr(target, "target_humidity")
    if target_humidity is not None:
        attributes["humidity_target"] = int(target_humidity)
    humidity = _attr(target, "humidity")
    if humidity is not None:
        attributes["humidity"] = humidity
    mist = _attr(target, "mist_level", "fog_level")
    if mist is not None:
        attributes["fan"] = mist
    water = _attr(target, "water_level_percent")
    if water is not None:
        attributes["water_level"] = water
    elif _attr(target, "water_level") is not None:
        attributes["water_level"] = _attr(target, "water_level")
    worktime = _attr(target, "worktime")
    if worktime is not None:
        attributes["worktime"] = worktime
    filtertime = _attr(target, "filtertime")
    if filtertime is not None:
        attributes["filter_life"] = filtertime
    display = _attr(target, "display_light")
    if display is not None:
        attributes["display"] = bool(display)
    ambient = _attr(target, "ambient_light")
    if ambient is not None:
        attributes["ambient_light"] = bool(ambient)
    power = "unknown" if on is None else ("on" if bool(on) else "off")
    return {"power": power, "state": power, "online": True, "attributes": attributes}


def state(device: Any) -> dict[str, Any]:
    manager = _manager()
    return normalize_device(_find(manager, device))


def power(device: Any, on: bool) -> dict[str, Any]:
    _actuate(device, lambda target: setattr(target, "is_on", bool(on)))
    return {"provider": "dreo", "device": getattr(device, "dev_id", ""),
            "power": "on" if on else "off"}


def toggle(device: Any) -> dict[str, Any]:
    current = state(device)["power"]
    if current == "unknown":
        raise ProviderError(
            f"cannot toggle {getattr(device, 'id', '?')!r}: Dreo reported no power state",
            "use `navig home on <id>` / `navig home off <id>` explicitly")
    return power(device, current != "on")


def _fan_level(value: Any) -> int:
    text = str(value or "").strip().lower()
    if text in FAN_LEVELS:
        return FAN_LEVELS[text]
    try:
        level = int(text)
    except ValueError as exc:
        raise ProviderError(f"fan speed must be 1–3 or low/medium/high, got {value!r}") from exc
    if not 1 <= level <= 3:
        raise ProviderError(f"fan speed must be 1–3, got {level}")
    return level


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    supported = {"power", "humidity", "mode", "fan"}
    unsupported = sorted(set(command) - supported)
    if unsupported:
        raise ProviderError(
            f"the Dreo provider cannot set: {', '.join(unsupported)}",
            "supported: power, humidity (target %), mode, fan (1–3 / low-medium-high)")
    sent: dict[str, Any] = {}

    def mutate(target: Any) -> None:
        if "power" in command:
            target.is_on = bool(command["power"])
            sent["power"] = bool(command["power"])
        if "humidity" in command:
            try:
                humidity = int(round(float(command["humidity"])))
            except (TypeError, ValueError) as exc:
                raise ProviderError(f"humidity must be 0–100, got {command['humidity']!r}") from exc
            low, high = _attr(target, "target_humidity_range", default=(30, 90)) or (30, 90)
            if not int(low) <= humidity <= int(high):
                raise ProviderError(
                    f"target humidity must be {int(low)}–{int(high)} for this Dreo model, "
                    f"got {humidity}")
            target.target_humidity = humidity
            sent["humidity"] = humidity
        if "mode" in command:
            wanted = str(command["mode"]).strip()
            modes = list(_attr(target, "modes", default=[]) or [])
            if modes and wanted.lower() not in [str(mode).lower() for mode in modes]:
                raise ProviderError(
                    f"mode {wanted!r} is not supported by this Dreo model",
                    f"available modes: {', '.join(str(mode) for mode in modes)}")
            target.mode = wanted
            sent["mode"] = wanted
        if "fan" in command:
            level = _fan_level(command["fan"])
            target.mist_level = level
            sent["fan"] = level

    if not command:
        raise ProviderError("nothing to set", "e.g. `navig home set dreo humidity=55`")
    _actuate(device, mutate)
    return {"provider": "dreo", "device": getattr(device, "dev_id", ""), "sent": sent}


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    raise ProviderError("a Dreo humidifier is not a vacuum",
                        "point the command at the vacuum's device id")


def check() -> dict[str, Any]:
    """``providers --check``: verify the account login and count its devices."""
    manager = _manager()
    devices = list(getattr(manager, "devices", []) or [])
    return {"provider": "dreo", "devices": len(devices),
            "names": [str(getattr(item, "name", "?")) for item in devices[:8]]}
