"""miIO local control — optional, ``python-miio``, for Xiaomi/Roborock vacuums and friends.

The token is the device's real credential; it is read from the environment variable the
inventory names (``token_env``) and never stored. A missing token, a wrong token, and a
missing dependency are three different messages, because they need three different fixes.
"""

from __future__ import annotations

from typing import Any

from navig_home.errors import HomeError
from navig_home.providers import base
from navig_home.providers.base import ProviderError, Readiness

INSTALL_HINT = (
    'install the optional extra: pip install "navig-home[miio]" '
    "(it brings python-miio) — then name the device token's environment variable"
)
TOKEN_HINT = (
    "the miIO token is a 32-character hex secret from the Xiaomi cloud: store it in an "
    "environment variable and name that variable with --token-env, never in the inventory"
)

VACUUM_METHODS: dict[str, tuple[str, ...]] = {
    "start": ("start",),
    "pause": ("pause",),
    "stop": ("stop",),
    "dock": ("home", "dock"),
    "spot": ("spot", "clean_spot", "app_spot"),
    "locate": ("locate", "find"),
}


def ready() -> Readiness:
    if base.installed("miio"):
        return Readiness("miio", True, "python-miio installed — local token control", "")
    return Readiness("miio", False, "python-miio is not installed", INSTALL_HINT)


def _miio() -> Any:
    return base.import_optional("miio", extra="miio", package="python-miio",
                                purpose="miIO local control")


def _token(device: Any) -> str:
    return base.device_secret(device, "the miIO device token")


def _ip(device: Any) -> str:
    address = str(getattr(device, "address", "") or "").strip()
    return address.rsplit(":", 1)[0] if address.count(":") == 1 else address


def _connection(device: Any) -> Any:
    miio = _miio()
    kind = str(getattr(device, "kind", "") or "")
    factory = None
    if kind == "vacuum":
        factory = getattr(miio, "Vacuum", None) or getattr(miio, "VacuumMiot", None)
    if factory is None:
        factory = getattr(miio, "Device", None)
    if factory is None:  # pragma: no cover - a broken install
        raise ProviderError(
            "the installed python-miio exposes no Device/Vacuum class",
            'reinstall it: pip install --force-reinstall "navig-home[miio]"',
        )
    try:
        return factory(_ip(device), _token(device))
    except HomeError:
        raise
    except Exception as exc:  # noqa: BLE001 - python-miio raises DeviceException
        raise ProviderError(
            f"python-miio could not open {getattr(device, 'id', '?')!r}: {str(exc)[:160]}",
            "check the address and the token; devices on a separate VLAN need routing",
        ) from exc


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    data = getattr(value, "data", None)
    if isinstance(data, dict):
        return dict(data)
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        try:
            result = to_dict()
        except Exception:  # noqa: BLE001 - a status object that refuses to convert
            result = None
        if isinstance(result, dict):
            return result
    attributes = getattr(value, "__dict__", None)
    if isinstance(attributes, dict):
        return {k: v for k, v in attributes.items() if not k.startswith("_")}
    return {}


def _status_dict(device: Any) -> dict[str, Any]:
    obj = _connection(device)
    try:
        return _as_dict(obj.status())
    except Exception as exc:  # noqa: BLE001 - python-miio raises DeviceException
        raise ProviderError(
            f"could not read {getattr(device, 'id', '?')!r} over miIO: {str(exc)[:160]}",
            "a wrong token or an unreachable IP is the usual cause",
        ) from exc


def _method(obj: Any, names: tuple[str, ...]) -> Any:
    for name in names:
        candidate = getattr(obj, name, None)
        if callable(candidate):
            return candidate
    return None


def _send(obj: Any, method: str, params: list[Any] | None = None) -> Any:
    """Call a named RPC: a convenience method when it exists, else the generic send()."""
    direct = getattr(obj, method, None)
    if callable(direct):
        try:
            return direct(*(params or []))
        except TypeError:
            return direct()
    sender = getattr(obj, "send", None)
    if callable(sender):
        try:
            return sender(method, params or [])
        except Exception as exc:  # noqa: BLE001 - python-miio raises DeviceException
            raise ProviderError(
                f"the miIO device rejected {method}: {str(exc)[:160]}",
                "this method may not exist on this model — check `navig home status`",
            ) from exc
    raise ProviderError(
        f"this miIO device has no {method} call",
        "the model may need a different provider (ha covers what Home Assistant knows)",
    )


def state(device: Any) -> dict[str, Any]:
    data = _status_dict(device)
    power_value = data.get("power", data.get("is_on"))
    if isinstance(power_value, bool):
        power = "on" if power_value else "off"
    elif power_value is None:
        power = "unknown"
    else:
        power = str(power_value).lower()
    attributes: dict[str, Any] = {}
    for source, target in (
        ("battery", "battery"),
        ("battery_level", "battery"),
        ("fan_speed", "fan"),
        ("fan_level", "fan"),
        ("humidity", "humidity"),
        ("target_humidity", "humidity_target"),
        ("temperature", "temperature"),
        ("target_temperature", "target_temp"),
        ("mode", "mode"),
        ("hvac_mode", "mode"),
        ("status", "status"),
        ("state", "status"),
        ("clean_time", "clean_time"),
        ("clean_area", "clean_area"),
        ("error_code", "error"),
    ):
        if source in data and data[source] is not None and target not in attributes:
            attributes[target] = data[source]
    return {
        "power": power,
        "state": str(data.get("state") or data.get("status") or power),
        "online": True,
        "attributes": attributes,
    }


def power(device: Any, on: bool) -> dict[str, Any]:
    obj = _connection(device)
    if str(getattr(device, "kind", "") or "") == "vacuum":
        method = _method(obj, ("start",) if on else ("stop",))
        if method is None:  # pragma: no cover - python-miio always has these
            raise ProviderError("this vacuum has no start/stop method")
        method()
        return {"provider": "miio", "action": "start" if on else "stop", "power": on}
    direct = _method(obj, ("on",) if on else ("off",))
    if direct is not None:
        direct()
    else:
        _send(obj, "set_power", ["on" if on else "off"])
    return {"provider": "miio", "action": "set_power", "power": on}


def toggle(device: Any) -> dict[str, Any]:
    current = state(device)["power"]
    if current == "unknown":
        raise ProviderError(
            f"cannot toggle {getattr(device, 'id', '?')!r}: miIO reported no power state",
            "use `navig home on <id>` / `navig home off <id>` explicitly",
        )
    return power(device, current != "on")


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    obj = _connection(device)
    calls: list[dict[str, Any]] = []
    if "power" in command:
        calls.append(power(device, bool(command["power"])))
    for key, value in command.items():
        if key == "power":
            continue
        if key == "dp":
            raise ProviderError("miIO has no datapoints in NAVIG's model",
                                "dp.<n> is the Tuya escape hatch")
        if key == "fan":
            _send(obj, "set_fan_speed", [str(value)])
            calls.append({"method": "set_fan_speed", "value": value})
        elif key == "target_temp":
            try:
                temperature = round(float(value), 1)
            except (TypeError, ValueError) as exc:
                raise ProviderError(f"target_temp must be a number, got {value!r}") from exc
            _send(obj, "set_target_temperature", [temperature])
            calls.append({"method": "set_target_temperature", "value": temperature})
        elif key == "humidity":
            try:
                level = int(round(float(value)))
            except (TypeError, ValueError) as exc:
                raise ProviderError(f"humidity must be 0–100, got {value!r}") from exc
            _send(obj, "set_humidity", [level])
            calls.append({"method": "set_humidity", "value": level})
        elif key == "mode":
            _send(obj, "set_mode", [str(value)])
            calls.append({"method": "set_mode", "value": str(value)})
        elif key == "brightness":
            try:
                level = int(round(float(value)))
            except (TypeError, ValueError) as exc:
                raise ProviderError(f"brightness must be 0–100, got {value!r}") from exc
            _send(obj, "set_brightness", [level])
            calls.append({"method": "set_brightness", "value": level})
        elif key == "color_temp":
            _send(obj, "set_color_temp", [int(value)])
            calls.append({"method": "set_color_temp", "value": int(value)})
        elif key == "color":
            try:
                red, green, blue = base.parse_hex_color(str(value))
            except ValueError as exc:
                raise ProviderError(str(exc), "use #rrggbb, e.g. #ff8800") from exc
            _send(obj, "set_rgb", [(red << 16) | (green << 8) | blue])
            calls.append({"method": "set_rgb", "value": [red, green, blue]})
        elif key == "volume":
            try:
                level = int(round(float(value) * 100))
            except (TypeError, ValueError) as exc:
                raise ProviderError(f"volume must be 0–1, got {value!r}") from exc
            _send(obj, "set_volume", [level])
            calls.append({"method": "set_volume", "value": level})
        else:
            raise ProviderError(f"the miIO provider cannot set {key!r}",
                                "supported: power, brightness, color, color_temp, "
                                "target_temp, mode, fan, humidity, volume")
    if not calls:
        raise ProviderError("nothing to set", "e.g. `navig home set <id> fan=turbo`")
    return {"provider": "miio", "device": getattr(device, "id", ""), "calls": calls}


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    names = VACUUM_METHODS.get(action)
    if names is None:
        raise ProviderError(f"unknown vacuum action {action!r}",
                            f"one of: {', '.join(VACUUM_METHODS)}")
    obj = _connection(device)
    method = _method(obj, names)
    if method is None:
        raise ProviderError(
            f"this miIO vacuum has no {action} method",
            "check the model with `navig home status`; Home Assistant's vacuum integration "
            "covers models python-miio does not",
        )
    method()
    return {"provider": "miio", "action": action, "method": names[0]}
