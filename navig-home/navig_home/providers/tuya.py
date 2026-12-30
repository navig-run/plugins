"""Tuya local control — optional, ``tinytuya``, explicit datapoint mapping.

Tuya devices speak a compact datapoint ("DP") protocol whose numbering is per-product,
so NAVIG never guesses: the inventory entry declares ``dps: {capability: "1"}`` (and an
optional ``scale`` for integer ranges such as brightness 10–1000). Without that map, the
provider refuses rather than sending a wrong datapoint to a real appliance.

``navig home connect tuya`` fills all of it in: it reads each device's key and function map
once from the owner's own Tuya developer project. Control stays on the local network.
"""

from __future__ import annotations

import colorsys
from typing import Any

from navig_home.errors import HomeError, NotConfigured
from navig_home.providers import base
from navig_home.providers.base import ProviderError, Readiness

INSTALL_HINT = (
    'install the optional extra: pip install "navig-home[tuya]" '
    "(it brings tinytuya) — then: navig home connect tuya"
)
KEY_HINT = (
    "the device's key may have changed (pairing it again makes a new one): "
    "navig home connect tuya reads it again"
)


def ready() -> Readiness:
    if base.installed("tinytuya"):
        return Readiness("tuya", True, "tinytuya installed — local DP control", "")
    return Readiness("tuya", False, "tinytuya is not installed", INSTALL_HINT)


def _tinytuya() -> Any:
    return base.import_optional("tinytuya", extra="tuya", package="tinytuya",
                                purpose="Tuya local control")


def _local_key(device: Any) -> str:
    return base.device_secret(device, "the Tuya local key")


def _address(device: Any) -> str:
    address = str(getattr(device, "address", "") or "").strip()
    return address.rsplit(":", 1)[0] if address.count(":") == 1 else address


def _connection(device: Any) -> Any:
    tinytuya = _tinytuya()
    factory = getattr(tinytuya, "Device", None)
    if factory is None:  # pragma: no cover - a broken install, not a code path
        raise ProviderError("the installed tinytuya has no Device class",
                            'reinstall it: pip install --force-reinstall "navig-home[tuya]"')
    version: Any = str(getattr(device, "version", "") or "3.3")
    try:
        version = float(version)
    except ValueError:
        pass
    try:
        connection = factory(str(getattr(device, "dev_id", "") or ""), _address(device),
                             _local_key(device), version=version)
        # tinytuya waits 5 s and tries 5 times: half a minute for a lamp that is unplugged.
        for setter, value in (("set_socketTimeout", 4), ("set_socketRetryLimit", 1)):
            if callable(getattr(connection, setter, None)):
                getattr(connection, setter)(value)
        return connection
    except HomeError:
        raise
    except Exception as exc:  # noqa: BLE001 - tinytuya raises its own error types
        raise ProviderError(
            f"tinytuya could not open device {getattr(device, 'id', '?')!r}: {str(exc)[:160]}",
            KEY_HINT,
        ) from exc


def read_dps(device: Any) -> dict[str, Any]:
    """Read the device's raw datapoints (public: other Tuya-OEM providers reuse this)."""
    dev = _connection(device)
    try:
        payload = dev.status()
    except Exception as exc:  # noqa: BLE001 - tinytuya raises its own error types
        raise ProviderError(
            f"could not read {getattr(device, 'id', '?')!r} over the Tuya local protocol: "
            f"{str(exc)[:160]}",
            "a wrong local key or protocol version is the usual cause — check both in the "
            "Tuya developer portal / app",
        ) from exc
    if isinstance(payload, dict) and payload.get("Error"):
        raise ProviderError(
            f"the Tuya device refused the request: {str(payload.get('Error'))[:160]}",
            KEY_HINT,
        )
    if not isinstance(payload, dict):
        payload = getattr(payload, "__dict__", {}) or {}
    raw = payload.get("dps") or {}
    return {str(key): value for key, value in raw.items()} if isinstance(raw, dict) else {}


def _scale(device: Any, capability: str) -> int:
    try:
        return max(1, int((getattr(device, "scale", {}) or {}).get(capability, 1)))
    except (TypeError, ValueError):
        return 1


def _dp(device: Any, capability: str) -> str:
    mapping = getattr(device, "dps", {}) or {}
    if capability not in mapping:
        raise NotConfigured(
            f"device {getattr(device, 'id', '?')!r} has no datapoint mapped for {capability!r}",
            "declare it on the device, e.g. `navig home add ... --dp brightness=2`, "
            "or send the raw value with `navig home set <id> dp.<n>=<value>`",
        )
    return str(mapping[capability])


def _from_device(device: Any, capability: str, value: Any) -> Any:
    scale = _scale(device, capability)
    if scale == 1:
        return value
    try:
        scaled = float(value) / scale
    except (TypeError, ValueError):
        return value
    return int(scaled) if scaled.is_integer() else round(scaled, 1)


def _to_device(device: Any, capability: str, value: Any) -> Any:
    scale = _scale(device, capability)
    if scale == 1:
        return value
    try:
        return int(round(float(value) * scale))
    except (TypeError, ValueError):
        return value


#: The white range of a Tuya bulb, warmest to coldest.
KELVIN = (2700, 6500)


def _temperature(device: Any, kelvin: Any) -> Any:
    """Kelvin → the bulb's own 0…max. Without a declared max the value is sent as it is."""
    top = _scale(device, "color_temp")
    if top == 1:
        return kelvin
    low, high = KELVIN
    return round((min(max(float(kelvin), low), high) - low) / (high - low) * top)


def _work_mode(device: Any, mode: str) -> dict[str, Any]:
    """A Tuya bulb ignores a colour while it is in white mode, and the reverse."""
    dp = (getattr(device, "dps", {}) or {}).get("work_mode")
    return {str(dp): mode} if dp else {}


def _write(device: Any, values: dict[str, Any]) -> None:
    dev = _connection(device)
    try:
        if hasattr(dev, "set_multiple_values"):
            answer = dev.set_multiple_values(values)
        elif len(values) == 1 and hasattr(dev, "set_value"):
            dp, value = next(iter(values.items()))
            answer = dev.set_value(dp, value)
        elif hasattr(dev, "set_status"):
            answer = dev.set_status(values)
        else:  # pragma: no cover - a very old tinytuya
            raise ProviderError("this tinytuya cannot write datapoints",
                                'upgrade it: pip install -U "navig-home[tuya]"')
    except ProviderError:
        raise
    except Exception as exc:  # noqa: BLE001 - tinytuya raises its own error types
        raise ProviderError(
            f"the Tuya device rejected the write: {str(exc)[:160]}",
            "check the datapoint map (--dp) and the local key",
        ) from exc
    # tinytuya reports an unreachable device or a wrong key in its answer, not as an error.
    if isinstance(answer, dict) and answer.get("Error"):
        raise ProviderError(
            f"{getattr(device, 'id', '?')!r} did not take the command: "
            f"{str(answer.get('Error'))[:160]}", KEY_HINT)


def tuya_colour(red: int, green: int, blue: int) -> str:
    """RGB → Tuya's 12-char HSV hex string (h 0–360, s/v 0–1000, each 4 hex digits)."""
    hue, saturation, value = colorsys.rgb_to_hsv(red / 255, green / 255, blue / 255)
    return f"{round(hue * 360):04x}{round(saturation * 1000):04x}{round(value * 1000):04x}"


#: What a Tuya robot vacuum says it is doing → one plain word.
_ROBOT_STATES = {
    **dict.fromkeys(("cleaning", "smart_clean", "smart", "random", "spiral", "wall_follow",
                     "wall_clean", "edge_clean", "zone_clean", "part_clean", "spot_clean",
                     "select_room", "mop_clean", "totaling", "goto_pos", "pos_arrived"),
                    "cleaning"),
    **dict.fromkeys(("goto_charge", "docking"), "returning"),
    **dict.fromkeys(("charging", "charge_done", "chargecompleted", "charging_with_breakpoint"),
                    "docked"),
    **dict.fromkeys(("paused", "pos_unarrive"), "paused"),
    **dict.fromkeys(("standby", "sleep", "idle"), "idle"),
    **dict.fromkeys(("fault", "error"), "error"),
}


def state(device: Any) -> dict[str, Any]:
    dps = read_dps(device)
    mapping = getattr(device, "dps", {}) or {}
    attributes: dict[str, Any] = {}
    for capability, dp in mapping.items():
        if str(dp) not in dps:
            continue
        value = _from_device(device, capability, dps[str(dp)])
        if capability == "brightness":
            attributes["brightness_pct"] = int(value)
        elif capability == "target_temp":
            attributes["target_temp"] = float(value)
        elif capability == "color_temp" and _scale(device, capability) > 1:
            low, high = KELVIN
            part = float(dps[str(dp)]) / _scale(device, capability)
            attributes["color_temp_kelvin"] = round(low + part * (high - low))
        elif capability == "work_mode":
            continue
        else:
            attributes[capability] = value
    power_value = attributes.pop("power", None)
    if isinstance(power_value, bool):
        power = "on" if power_value else "off"
    elif power_value is None:
        power = "unknown"
    else:
        power = str(power_value).lower()
    robot = _ROBOT_STATES.get(str(attributes.get("status", "")).lower(), "")
    if robot:
        power = "on" if robot == "cleaning" else "off"
    return {
        "power": power,
        "state": robot or power,
        "online": True,
        "attributes": attributes,
    }


def power(device: Any, on: bool) -> dict[str, Any]:
    dp = _dp(device, "power")
    _write(device, {dp: bool(on)})
    return {"provider": "tuya", "device": getattr(device, "dev_id", ""), "power": on,
            "sent": {dp: bool(on)}}


def toggle(device: Any) -> dict[str, Any]:
    current = state(device)["power"]
    if current == "unknown":
        raise ProviderError(
            f"cannot toggle {getattr(device, 'id', '?')!r}: its power datapoint reported "
            "no usable value",
            "use `navig home on <id>` / `navig home off <id>` explicitly",
        )
    return power(device, current != "on")


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    unsupported: list[str] = []
    for key, value in command.items():
        if key == "dp":
            if not isinstance(value, dict):
                raise ProviderError("dp must be a mapping of datapoint number → value")
            values.update({str(dp): item for dp, item in value.items()})
        elif key == "power":
            values[_dp(device, "power")] = bool(value)
        elif key == "color":
            if not isinstance(value, (list, tuple)) or len(value) != 3:
                try:
                    red, green, blue = base.parse_hex_color(str(value))
                except ValueError as exc:
                    raise ProviderError(str(exc), "use #rrggbb, e.g. #ff8800") from exc
            else:
                red, green, blue = (int(component) for component in value)
            values[_dp(device, "color")] = tuya_colour(red, green, blue)
            values.update(_work_mode(device, "colour"))
        elif key == "color_temp":
            values[_dp(device, key)] = _temperature(device, value)
            values.update(_work_mode(device, "white"))
        elif key in ("brightness", "target_temp", "mode", "fan", "humidity"):
            values[_dp(device, key)] = _to_device(device, key, value)
        else:
            unsupported.append(key)
    if unsupported:
        raise ProviderError(
            f"the Tuya provider cannot set: {', '.join(sorted(unsupported))}",
            "supported: power, brightness, color, color_temp, target_temp, mode, fan, "
            "humidity, dp.<n>",
        )
    if not values:
        raise ProviderError("nothing to set", "e.g. `navig home set <id> brightness=40`")
    _write(device, values)
    return {"provider": "tuya", "device": getattr(device, "dev_id", ""), "sent": values}


def _action_values(device: Any, action: str) -> dict[str, Any]:
    """``"1=true, 4=smart"`` (the inventory's ``actions``) → ``{"1": True, "4": "smart"}``."""
    values: dict[str, Any] = {}
    for pair in str((getattr(device, "actions", {}) or {}).get(action, "")).split(","):
        dp, _, raw = pair.strip().partition("=")
        if dp.strip().isdigit() and raw.strip():
            text = raw.strip()
            values[dp.strip()] = {"true": True, "false": False}.get(
                text.lower(), int(text) if text.lstrip("-").isdigit() else text)
    return values


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    values = _action_values(device, action)
    if not values:
        known = ", ".join(sorted(getattr(device, "actions", {}) or {}))
        raise ProviderError(
            f"{getattr(device, 'id', '?')!r} has no {action!r} action",
            f"it knows: {known}" if known else
            "NAVIG will not guess a value for a real robot: `navig home connect tuya` reads "
            "them from your Tuya project")
    _write(device, values)
    return {"provider": "tuya", "device": getattr(device, "dev_id", ""), "action": action,
            "sent": values}


# ── reading a device's function map from the owner's Tuya project ────────

CLOUD_HINT = (
    "in your project on platform.tuya.com: link your Smart Life app account by its QR code, "
    "subscribe to IoT Core, and choose the data centre your account is in"
)
REGIONS = ("eu", "eu-w", "us", "us-e", "in", "sg", "cn")

_KINDS = {
    **dict.fromkeys(("dj", "dd", "xdd", "fwd", "dc", "tgq", "tyndj"), "light"),
    **dict.fromkeys(("cz", "kg", "pc", "tdq"), "switch"),
    **dict.fromkeys(("kt", "ktkzq", "wk", "qn"), "climate"),
    **dict.fromkeys(("wsdcg", "pir", "mcs", "ywbj", "sj"), "sensor"),
    "sd": "vacuum", "jsq": "humidifier", "cs": "humidifier", "kj": "purifier",
}

#: Our word → the Tuya codes that mean it, best first.
_CODES: dict[str, tuple[str, ...]] = {
    "power": ("switch_led", "switch", "switch_1", "power", "power_go"),
    "brightness": ("bright_value_v2", "bright_value"),
    "color": ("colour_data_v2", "colour_data"),
    "color_temp": ("temp_value_v2", "temp_value"),
    "work_mode": ("work_mode",),
    "target_temp": ("temp_set",),
    "humidity": ("dehumidify_set_value", "humidity_set"),
    "mode": ("mode",),
    "fan": ("suction", "fan_speed_enum", "speed", "windspeed"),
    "battery": ("battery_percentage", "electricity_left", "residual_electricity"),
    "status": ("status",),
}


def read_map(category: str, mapping: dict[str, Any]) -> dict[str, Any]:
    """Tuya's function map of one device → the inventory's ``kind``, ``dps``, ``scale``,
    ``actions`` and ``capabilities``. Only what the device itself publishes, never a guess."""
    codes: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for dp, entry in (mapping or {}).items():
        if isinstance(entry, dict) and entry.get("code") and str(dp).isdigit():
            values = entry.get("values")
            codes[str(entry["code"])] = (str(dp), str(entry.get("type") or ""),
                                         values if isinstance(values, dict) else {})
    kind = _KINDS.get(str(category or ""), "other")
    dps: dict[str, str] = {}
    scale: dict[str, int] = {}
    for word, candidates in _CODES.items():
        code = next((item for item in candidates if item in codes), "")
        if not code:
            continue
        dp, _type, values = codes[code]
        if word == "brightness":
            top = int(values.get("max") or 1000)
            if top % 100:  # the first bulbs count 25-255: no whole step per percent
                continue
            scale[word] = top // 100
        elif word == "color_temp":
            scale[word] = int(values.get("max") or 1000)
        elif word == "color" and int(dp) < 20:
            continue  # the same first bulbs use another colour format
        elif word == "target_temp" and int(values.get("scale") or 0):
            scale[word] = 10 ** int(values["scale"])
        dps[word] = dp
    actions = _vacuum_actions(codes) if kind == "vacuum" else {}
    capabilities = [word for word in ("power", "brightness", "color", "color_temp",
                                      "target_temp", "humidity", "mode", "fan") if word in dps]
    if "power" in dps:
        capabilities.insert(1, "toggle")
    if actions:
        capabilities.append("vacuum")
    if kind == "sensor" or not capabilities:
        capabilities.append("sensor")
    return {"kind": kind, "dps": {k: v for k, v in dps.items() if v}, "scale": scale,
            "actions": actions, "capabilities": capabilities}


def _vacuum_actions(codes: dict[str, tuple[str, str, dict[str, Any]]]) -> dict[str, str]:
    """What start, pause, stop, dock and locate are on this robot (the same reading of the
    ``sd`` category as Home Assistant's Tuya integration)."""
    actions: dict[str, str] = {}
    modes = [str(item) for item in codes.get("mode", ("", "", {}))[2].get("range") or []]

    def flag(code: str, value: bool) -> str:
        dp, kind, _values = codes.get(code, ("", "", {}))
        return f"{dp}={str(value).lower()}" if dp and kind.lower() in ("boolean", "bool", "") else ""

    go = codes.get("power_go")
    if go and go[1].lower() == "enum":
        options = [str(item) for item in go[2].get("range") or []]
        choice = next((item for item in ("smart", "auto") if item in options), "")
        actions["start"] = f"{go[0]}={choice}" if choice else ""
        actions["dock"] = f"{go[0]}=chargego" if "chargego" in options else ""
    else:
        actions["start"] = flag("power_go", True) or flag("power", True)
        actions["stop"] = flag("power_go", False) or flag("power", False)
    actions["pause"] = flag("pause", True) or flag("power_go", False)
    actions["dock"] = (flag("switch_charge", True) or actions.get("dock")
                       or (f"{codes['mode'][0]}=chargego" if "chargego" in modes else ""))
    actions["locate"] = flag("seek", True)
    return {name: value for name, value in actions.items() if value}


def cloud_devices(key: str, secret: str, region: str, *,
                  factory: Any = None) -> list[dict[str, Any]]:
    """Every device linked to the owner's Tuya project, with its local key and function map."""
    make = factory or getattr(_tinytuya(), "Cloud", None)
    try:
        cloud = make(apiRegion=region, apiKey=key, apiSecret=secret)
        error = getattr(cloud, "error", None)
        rows = [] if error else cloud.getdevices(include_map=True)
    except Exception as exc:  # noqa: BLE001 - tinytuya and requests raise their own types
        raise ProviderError(f"the Tuya project could not be read ({type(exc).__name__})",
                            CLOUD_HINT) from exc
    if error or isinstance(rows, dict):
        answer = error or rows
        detail = str(answer.get("Payload") or answer.get("Error") or "")
        raise ProviderError(f"Tuya refused: {detail[:160]}", CLOUD_HINT)
    return [row for row in rows if isinstance(row, dict) and row.get("id")]
