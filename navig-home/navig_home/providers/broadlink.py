"""Broadlink IR — optional, for air conditioners and other remote-only appliances.

An IR blaster does not know what it is pointing at: the only truth is the learned hex
packet. NAVIG therefore never invents a code — the inventory stores the learned packets
under logical keys (``ir: {on: "2600…", off: "2600…", cool_22: "2600…"}``), and a missing
key is reported as "learn it first", not silently skipped.
"""

from __future__ import annotations

from typing import Any

from navig_home.errors import NotConfigured
from navig_home.providers import base
from navig_home.providers.base import ProviderError, Readiness

INSTALL_HINT = (
    'install the optional extra: pip install "navig-home[broadlink]" '
    "(it brings the broadlink package) — the IR codes still have to be learned"
)
CODE_HINT = (
    "learn the packet once in the Broadlink app, then store its hex on the device: "
    "`navig home add <name> --provider broadlink --address <ip> --mac <mac> "
    "--devtype 0x2712 --ir on=<hex> --ir off=<hex>`"
)


def ready() -> Readiness:
    if base.installed("broadlink"):
        return Readiness("broadlink", True, "broadlink installed — learned IR codes", "")
    return Readiness("broadlink", False, "the broadlink package is not installed", INSTALL_HINT)


def _broadlink() -> Any:
    return base.import_optional("broadlink", extra="broadlink", package="broadlink",
                                purpose="Broadlink IR control")


def _mac_bytes(device: Any) -> bytes:
    mac = str(getattr(device, "mac", "") or "")
    digits = "".join(ch for ch in mac if ch.isalnum())
    if len(digits) != 12:
        raise NotConfigured(
            f"device {getattr(device, 'id', '?')!r} needs its MAC address for Broadlink",
            "find it in the Broadlink app or your router's client list, then add with "
            "--mac aa:bb:cc:dd:ee:ff",
        )
    return bytes.fromhex(digits)


def _devtype(device: Any) -> int:
    raw = str(getattr(device, "devtype", "") or "").strip()
    if not raw:
        raise NotConfigured(
            f"device {getattr(device, 'id', '?')!r} needs its Broadlink device type",
            "the common IR blasters are 0x2712 (RM mini 3) and 0x2737 (RM pro) — "
            "add --devtype 0x2712",
        )
    try:
        return int(raw, 16) if raw.lower().startswith("0x") else int(raw)
    except ValueError as exc:
        raise ProviderError(f"devtype {raw!r} is not a number",
                            "use a hex value like 0x2712") from exc


def _connection(device: Any) -> Any:
    broadlink = _broadlink()
    address = str(getattr(device, "address", "") or "").strip().rsplit(":", 1)[0]
    mac = _mac_bytes(device)
    devtype = _devtype(device)
    factory = getattr(broadlink, "Device", None)
    try:
        dev = factory((address, 80), mac, devtype) if factory else \
            broadlink.gendevice(devtype, (address, 80), mac)
    except Exception as exc:  # noqa: BLE001 - the library raises its own errors
        raise ProviderError(
            f"broadlink could not construct device {getattr(device, 'id', '?')!r}: "
            f"{str(exc)[:160]}",
            "check the address, MAC and devtype",
        ) from exc
    try:
        dev.auth()
    except Exception as exc:  # noqa: BLE001 - the library raises its own errors
        raise ProviderError(
            f"could not authenticate with the Broadlink device at {address}: "
            f"{str(exc)[:160]}",
            "check the device is powered and on this network; MAC/devtype identify it",
        ) from exc
    return dev


def _code(device: Any, key: str) -> bytes:
    codes = getattr(device, "ir", {}) or {}
    if key not in codes:
        available = ", ".join(sorted(codes)) or "none"
        raise NotConfigured(
            f"no learned IR code stored for {key!r} on {getattr(device, 'id', '?')!r}",
            f"{CODE_HINT} — stored keys: {available}",
        )
    try:
        return bytes.fromhex(str(codes[key]))
    except ValueError as exc:
        raise ProviderError(f"IR code {key!r} is not valid hex") from exc


def send_code(device: Any, key: str) -> dict[str, Any]:
    dev = _connection(device)
    packet = _code(device, key)
    try:
        dev.send_data(packet)
    except Exception as exc:  # noqa: BLE001 - the library raises its own errors
        raise ProviderError(
            f"the Broadlink device did not send the {key!r} code: {str(exc)[:160]}",
            "check the blaster is in range and that the code was learned for this model",
        ) from exc
    return {"provider": "broadlink", "code": key, "bytes": len(packet)}


def state(device: Any) -> dict[str, Any]:
    raise ProviderError(
        "an IR blaster is send-only — there is no state to read",
        "NAVIG records what it sent, not what the appliance did; use a provider that "
        "reports state (ha) when you need feedback",
    )


def power(device: Any, on: bool) -> dict[str, Any]:
    return send_code(device, "on" if on else "off")


def toggle(device: Any) -> dict[str, Any]:
    raise ProviderError(
        "an IR appliance has no readable state, so a toggle cannot be safe",
        "use `navig home on <id>` / `navig home off <id>` — the learned on/off codes",
    )


def _pick_code(device: Any, candidates: list[str]) -> str:
    codes = getattr(device, "ir", {}) or {}
    for candidate in candidates:
        if candidate and candidate in codes:
            return candidate
    available = ", ".join(sorted(codes)) or "none"
    raise NotConfigured(
        f"no learned IR code matches this setting on {getattr(device, 'id', '?')!r}",
        f"tried: {', '.join(c for c in candidates if c) or '(none)'} — stored keys: {available}",
    )


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    sent: list[dict[str, Any]] = []
    if "power" in command:
        sent.append(power(device, bool(command["power"])))
    if "target_temp" in command or "mode" in command:
        mode = str(command.get("mode") or "")
        temperature = command.get("target_temp")
        candidates: list[str] = []
        if mode and temperature is not None:
            try:
                candidates.append(f"{mode}_{int(float(temperature))}")
            except (TypeError, ValueError):
                raise ProviderError(f"target_temp must be a number, got {temperature!r}") from None
        if mode:
            candidates.append(mode)
        if temperature is not None:
            candidates.append(f"temp_{int(float(temperature))}")
        sent.append(send_code(device, _pick_code(device, candidates)))
    if "fan" in command:
        fan = str(command["fan"])
        sent.append(send_code(device, _pick_code(device, [f"fan_{fan}", fan])))
    unsupported = sorted(set(command) - {"power", "target_temp", "mode", "fan"})
    if unsupported:
        raise ProviderError(
            f"an IR blaster cannot set: {', '.join(unsupported)}",
            "learn one code per state you need (mode_temp, fan_<name>) and add it with --ir",
        )
    if not sent:
        raise ProviderError("nothing to set", "e.g. `navig home climate <id> temp 22`")
    return {"provider": "broadlink", "sent": sent}


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    raise ProviderError("an IR blaster is not a vacuum",
                        "point the command at the vacuum's device id")
