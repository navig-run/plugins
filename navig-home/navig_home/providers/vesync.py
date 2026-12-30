"""VeSync — Levoit air purifiers (and the rest of the VeSync family).

``pyvesync`` is the library behind Home Assistant's built-in ``vesync`` integration. It
talks to the VeSync cloud with the owner's account (the Levoit app login), so there is no
local protocol to discover.

pyvesync 3.x is asynchronous (``await manager.login()`` / ``await device.turn_on()``);
2.x was synchronous. This provider adapts to whichever version is installed: one short
``_maybe()`` boundary awaits what is awaitable, so the same code path works for both. A
CLI call opens one short-lived manager session, does the one thing, and closes it. Devices
are matched by ``cid`` (the inventory's ``dev_id``) or by name.

Credentials are account-level and live in the NAVIG vault (``navig home connect vesync``);
``NAVIG_VESYNC_USERNAME`` / ``NAVIG_VESYNC_PASSWORD`` and the config keys still work.
``vesync.country_code`` picks the region of an account outside the default one. Never
stored in the inventory or printed.
"""

from __future__ import annotations

import asyncio
import enum
import inspect
from typing import Any, Awaitable, Callable

from navig_home.errors import NotConfigured
from navig_home.providers import base
from navig_home.providers.base import ProviderError, Readiness

INSTALL_HINT = (
    'install the optional extra: pip install "navig-home[vesync]" '
    "(it brings pyvesync) — then: navig home connect vesync"
)
CREDENTIAL_HINT = (
    "sign in with the account the Levoit/VeSync app uses: navig home connect vesync. "
    "Two-step verification must be off in that app"
)
#: pyvesync's product types → inventory kinds.
PRODUCT_KINDS = {"air purifier": "purifier", "purifier": "purifier",
                 "humidifier": "humidifier", "bulb": "light", "outlet": "switch",
                 "switch": "switch", "fan": "switch"}
MODE_METHODS = {"auto": "auto_mode", "manual": "manual_mode", "sleep": "sleep_mode"}


def ready() -> Readiness:
    if base.installed("pyvesync"):
        return Readiness("vesync", True,
                         "pyvesync installed — VeSync cloud (Levoit purifiers)", "")
    return Readiness("vesync", False, "pyvesync is not installed", INSTALL_HINT)


def _module() -> Any:
    return base.import_optional("pyvesync", extra="vesync", package="pyvesync",
                                purpose="VeSync (Levoit) cloud control")


def credentials() -> tuple[str, str]:
    username = base.credential("home/vesync/username",
                               ("NAVIG_VESYNC_USERNAME", "NAVIG_VESYNC_EMAIL"),
                               "vesync.username").strip()
    password = base.credential("home/vesync/password", ("NAVIG_VESYNC_PASSWORD",),
                               "vesync.password").strip()
    if not (username and password):
        raise NotConfigured("the VeSync account credentials are not configured",
                            CREDENTIAL_HINT)
    return username, password


def country() -> str:
    return base.credential("home/vesync/country", ("NAVIG_VESYNC_COUNTRY",),
                           "vesync.country_code").strip().upper()


def time_zone() -> str:
    return base.env_or_config(("NAVIG_VESYNC_TZ",), "vesync.time_zone").strip()


def is_async(module: Any | None = None) -> bool:
    module = module or _module()
    login = getattr(getattr(module, "VeSync", None), "login", None)
    return inspect.iscoroutinefunction(login)


def _manager(module: Any) -> Any:
    username, password = credentials()
    factory = getattr(module, "VeSync", None)
    if factory is None:  # pragma: no cover - a broken install
        raise ProviderError("the installed pyvesync exposes no VeSync class",
                            'reinstall it: pip install --force-reinstall "navig-home[vesync]"')
    parameters = inspect.signature(factory).parameters
    kwargs: dict[str, Any] = {}
    if "country_code" in parameters and country():
        kwargs["country_code"] = country()
    if "time_zone" in parameters and time_zone():
        kwargs["time_zone"] = time_zone()
    try:
        return factory(username, password, **kwargs)
    except Exception as exc:  # noqa: BLE001 - pyvesync raises its own errors
        raise ProviderError(f"could not create the VeSync session: {str(exc)[:160]}",
                            CREDENTIAL_HINT) from exc


async def _maybe(value: Any) -> Any:
    """Await a pyvesync 3 call; return a pyvesync 2 value unchanged."""
    if inspect.isawaitable(value):
        return await value
    return value


def _plain(value: Any) -> Any:
    if isinstance(value, enum.Enum):
        return value.value
    return value


def _power_from(value: Any) -> str:
    value = _plain(value)
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, (int, float)):
        return "on" if value else "off"
    text = str(value).strip().lower()
    if text in ("on", "enabled", "true", "1"):
        return "on"
    if text in ("off", "disabled", "false", "0"):
        return "off"
    return text or "unknown"


def _read(target: Any, *names: str) -> Any:
    state = getattr(target, "state", None)
    for name in names:
        if state is not None and hasattr(state, name):
            value = getattr(state, name)
            if value is not None:
                return value
        if hasattr(target, name):
            value = getattr(target, name)
            if value is not None:
                return value
    return None


def normalize_device(target: Any) -> dict[str, Any]:
    """A pyvesync device object → NAVIG's normalized state shape."""
    power_raw = _read(target, "device_status", "is_on")
    attributes: dict[str, Any] = {}
    for source, name in (
        ("mode", "mode"),
        ("fan_level", "fan"),
        ("fan_set_level", "fan"),
        ("pm25", "pm25"),
        ("air_quality_level", "air_quality"),
        ("aq_percent", "air_quality_percent"),
        ("filter_life", "filter_life"),
        ("temperature", "temperature"),
        ("humidity", "humidity"),
        ("child_lock", "child_lock"),
        ("auto_preference_type", "auto_preference"),
    ):
        value = _plain(_read(target, source))
        if value is not None and value != -999:  # -999: this model does not report it
            attributes[name] = value
    display = _plain(_read(target, "display_status"))
    if display is not None:
        attributes["display"] = str(display).lower() in ("on", "enabled", "true")
    nightlight = _plain(_read(target, "nightlight_status"))
    if nightlight is not None:
        attributes["night_light"] = str(nightlight).lower() not in ("off", "0", "false", "")
    connection = _plain(_read(target, "connection_status"))
    online = (str(connection).lower() in ("online", "on", "connected", "true")
              if connection is not None else True)
    power = _power_from(power_raw)
    return {"power": power, "state": power, "online": online, "attributes": attributes}


def _find(devices: list[Any], device: Any) -> Any:
    if not devices:
        raise ProviderError("the VeSync account has no devices",
                            "add the purifier in the VeSync/Levoit app first")
    wanted_cid = str(getattr(device, "dev_id", "") or "").strip()
    wanted_name = str(getattr(device, "name", "") or "").strip().lower()
    for candidate in devices:
        cid = str(getattr(candidate, "cid", "") or "")
        if wanted_cid and cid and cid == wanted_cid:
            return candidate
    for candidate in devices:
        name = str(getattr(candidate, "device_name", None)
                   or getattr(candidate, "name", "") or "").lower()
        if wanted_name and name == wanted_name:
            return candidate
    available = ", ".join(
        f"{getattr(item, 'device_name', getattr(item, 'name', '?'))} "
        f"({getattr(item, 'cid', '?')})" for item in devices[:6])
    raise NotConfigured(
        f"no VeSync device matches {getattr(device, 'id', '?')!r}",
        f"available devices: {available}. Set the cid on the inventory entry with "
        "`navig home add ... --replace --dev-id <cid>`",
    )


def _device_list(manager: Any) -> list[Any]:
    devices = getattr(manager, "devices", None)
    if devices is None:
        return []
    return list(devices)


def _session(action: Callable[[Any], Awaitable[Any]]) -> Any:
    """Run one async action against one logged-in manager (works for v2 and v3)."""
    module = _module()
    manager = _manager(module)

    async def work() -> Any:
        enter = getattr(manager, "__aenter__", None)
        if callable(enter):
            await _maybe(enter())
        try:
            try:
                logged_in = await _maybe(manager.login())
            except Exception as exc:  # noqa: BLE001 - pyvesync errors
                if "TwoFactor" in type(exc).__name__:
                    raise ProviderError(
                        "VeSync asked for a two-step verification code",
                        "switch two-step verification off in the VeSync app, then connect "
                        "again: NAVIG cannot answer it every time it signs in") from exc
                raise ProviderError(f"the VeSync login failed: {str(exc)[:160]}",
                                    CREDENTIAL_HINT) from exc
            if not logged_in:
                raise ProviderError("VeSync refused the account credentials",
                                    CREDENTIAL_HINT)
            await _maybe(manager.update())
            return await action(manager)
        finally:
            exit_method = getattr(manager, "__aexit__", None)
            if callable(exit_method):
                try:
                    await _maybe(exit_method(None, None, None))
                except Exception:  # noqa: BLE001 - teardown must not mask the result
                    pass

    return asyncio.run(work())


def state(device: Any) -> dict[str, Any]:
    async def action(manager: Any) -> dict[str, Any]:
        return normalize_device(_find(_device_list(manager), device))

    return _session(action)


async def _set_power(target: Any, on: bool) -> None:
    toggle = getattr(target, "toggle_switch", None)
    if callable(toggle):
        result = await _maybe(toggle(bool(on)))
        if result is False:
            raise ProviderError(f"VeSync refused power {'on' if on else 'off'}")
        return
    method = getattr(target, "turn_on" if on else "turn_off", None)
    if not callable(method):
        raise ProviderError("this pyvesync device has no power method",
                            "upgrade pyvesync (`navig-home[vesync]`) or use Home Assistant")
    result = await _maybe(method())
    if result is False:
        raise ProviderError(f"VeSync refused power {'on' if on else 'off'}")


def power(device: Any, on: bool) -> dict[str, Any]:
    async def action(manager: Any) -> dict[str, Any]:
        target = _find(_device_list(manager), device)
        await _set_power(target, on)
        return {"provider": "vesync", "device": getattr(device, "dev_id", ""),
                "power": "on" if on else "off"}

    return _session(action)


def toggle(device: Any) -> dict[str, Any]:
    async def action(manager: Any) -> dict[str, Any]:
        target = _find(_device_list(manager), device)
        current = _power_from(_read(target, "device_status", "is_on"))
        if current not in ("on", "off"):
            raise ProviderError(
                f"cannot toggle {getattr(device, 'id', '?')!r}: no readable power state",
                "use `navig home on <id>` / `navig home off <id>` explicitly")
        await _set_power(target, current != "on")
        return {"provider": "vesync", "device": getattr(device, "dev_id", ""),
                "power": "off" if current == "on" else "on"}

    return _session(action)


async def _set_mode(target: Any, mode: str) -> None:
    setter = getattr(target, "set_mode", None)
    if callable(setter):
        result = await _maybe(setter(mode))
        if result is False:
            raise ProviderError(f"VeSync refused mode {mode!r}")
        return
    shortcut = getattr(target, MODE_METHODS.get(mode.lower(), ""), None)
    if callable(shortcut):
        result = await _maybe(shortcut())
        if result is False:
            raise ProviderError(f"VeSync refused mode {mode!r}")
        return
    raise ProviderError(
        f"this pyvesync device cannot set mode {mode!r}",
        "supported modes come from the device (`auto`, `manual`, `sleep`)")


async def _set_fan(target: Any, level: int) -> None:
    setter = getattr(target, "set_fan_speed", None)
    if callable(setter):
        result = await _maybe(setter(level))
    else:
        setter = getattr(target, "change_fan_speed", None)
        if not callable(setter):
            raise ProviderError("this pyvesync device cannot set fan speed",
                                "the purifier may expose only modes; use `mode=auto`")
        result = await _maybe(setter(level))
    if result is False:
        raise ProviderError(f"VeSync refused fan level {level}",
                            "levels come from the device's supported list")


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    supported = {"power", "mode", "fan"}
    unsupported = sorted(set(command) - supported)
    if unsupported:
        raise ProviderError(
            f"the VeSync provider cannot set: {', '.join(unsupported)}",
            "supported: power, mode (auto/manual/sleep), fan (1–3)")

    async def action(manager: Any) -> dict[str, Any]:
        target = _find(_device_list(manager), device)
        sent: dict[str, Any] = {}
        if "power" in command:
            await _set_power(target, bool(command["power"]))
            sent["power"] = bool(command["power"])
        if "mode" in command:
            mode = str(command["mode"]).strip()
            await _set_mode(target, mode)
            sent["mode"] = mode
        if "fan" in command:
            try:
                level = int(str(command["fan"]).strip())
            except ValueError as exc:
                raise ProviderError(
                    f"fan must be a level number (1–3), got {command['fan']!r}") from exc
            levels = [_plain(item) for item in
                      (getattr(target, "fan_levels", []) or [])]
            if levels and level not in levels:
                raise ProviderError(
                    f"fan level {level} is not supported by this purifier",
                    f"available levels: {', '.join(str(item) for item in levels)}")
            await _set_fan(target, level)
            sent["fan"] = level
        if not sent:
            raise ProviderError("nothing to set", "e.g. `navig home set levoit mode=auto`")
        return {"provider": "vesync", "device": getattr(device, "dev_id", ""),
                "sent": sent}

    return _session(action)


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    raise ProviderError("a Levoit purifier is not a vacuum",
                        "point the command at the vacuum's device id")


def account_devices() -> list[dict[str, Any]]:
    """Every device on the account, in the inventory's words."""
    async def action(manager: Any) -> list[dict[str, Any]]:
        return [{
            "dev_id": str(getattr(item, "cid", "") or ""),
            "name": str(getattr(item, "device_name", "") or "VeSync device"),
            "model": str(getattr(item, "device_type", "") or ""),
            "mac": str(getattr(item, "mac_id", "") or ""),
            "kind": PRODUCT_KINDS.get(str(_plain(getattr(item, "product_type", ""))).lower(),
                                      "other"),
        } for item in _device_list(manager)]

    return _session(action)


def check() -> dict[str, Any]:
    """``providers --check``: verify the account login and count its devices."""
    async def action(manager: Any) -> dict[str, Any]:
        devices = _device_list(manager)
        return {"provider": "vesync", "devices": len(devices),
                "names": [str(getattr(item, "device_name", getattr(item, "name", "?")))
                          for item in devices[:8]]}

    return _session(action)
