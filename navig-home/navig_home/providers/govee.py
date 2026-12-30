"""Govee — LAN UDP first (instant, no key), developer cloud second (state + scenes).

Two documented paths, implemented here directly (this plugin does not depend on
``navig-lights``):

* **LAN** — multicast discovery on ``239.255.255.250:4001``, replies on 4002, control on
  4003. The per-device *LAN Control* switch in the Govee Home app must be on. A light
  answers ``devStatus`` with its power, brightness and colour.
* **Cloud** — your own Developer API key from https://developer.govee.com. Lists devices,
  reads state, applies scenes, and works off-network.

Both are safe to attempt without hardware installed: every failure carries the exact next
step.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from typing import Any

from navig_home.errors import NotConfigured
from navig_home.providers import base
from navig_home.providers.base import ProviderError, Readiness

MULTICAST_GROUP = "239.255.255.250"
DISCOVERY_PORT = 4001
LISTEN_PORT = 4002
CONTROL_PORT = 4003
CLOUD_BASE = "https://developer-api.govee.com/v1"
DEFAULT_TIMEOUT = 2.0
#: Every light answers to port 4002 on this machine, so one question is asked at a time.
_LISTENING = threading.Lock()

CLOUD_HINT = (
    "create an API key at https://developer.govee.com, then set GOVEE_API_KEY "
    "(or navig config set govee.api_key <key>) — LAN control keeps working without it. "
    "Newer Govee SKUs are Matter: commission those through Home Assistant and use "
    "--provider ha; `navig lights` stays LAN/cloud for lamps"
)


def ready() -> Readiness:
    key = base.govee_key()
    if key:
        return Readiness("govee", True, f"LAN UDP + cloud key {base.masked(key)}", "")
    return Readiness(
        "govee",
        True,
        "LAN UDP (no key) — scenes need GOVEE_API_KEY",
        "switch on LAN Control for each light in the Govee Home app",
    )


# ── LAN protocol ─────────────────────────────────────────────────────────


def scan_packet() -> bytes:
    return json.dumps({"msg": {"cmd": "scan", "data": {"account_topic": "reserve"}}}).encode()


def lan_scan(timeout: float = DEFAULT_TIMEOUT, source: str = "") -> list[dict[str, Any]]:
    """Multicast Govee discovery; returns ``{ip, sku, device, name}`` per reply.

    ``source`` is this machine's address on the network to ask, when it is not the default."""
    with _LISTENING:
        return _lan_scan(timeout, source)


def _lan_scan(timeout: float, source: str) -> list[dict[str, Any]]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    found: dict[str, dict[str, Any]] = {}
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(min(0.5, max(0.1, timeout)))
        try:
            sock.bind(("", LISTEN_PORT))
        except OSError:
            return []  # 4002 busy (another scanner) — do not disturb it
        try:
            if source:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                                socket.inet_aton(source))
            sock.sendto(scan_packet(), (MULTICAST_GROUP, DISCOVERY_PORT))
        except OSError:
            return []
        deadline = timeout
        end = time.monotonic() + max(0.1, deadline)
        while time.monotonic() < end:
            try:
                data, address = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            reply = parse_lan_response(data)
            if reply is None:
                continue
            ip = str(reply.get("ip") or address[0])
            reply["ip"] = ip
            found.setdefault(ip, reply)
        return list(found.values())
    finally:
        sock.close()


def parse_lan_response(data: bytes) -> dict[str, Any] | None:
    """Decode one Govee LAN reply; None when it is not a Govee scan answer."""
    try:
        payload = json.loads(data.decode("utf-8", "replace"))
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    info = ((payload.get("msg") or {}).get("data") or {})
    if not isinstance(info, dict) or not info:
        return None
    return {
        "ip": str(info.get("ip") or ""),
        "sku": str(info.get("sku") or ""),
        "device": str(info.get("device") or ""),
        "name": str(info.get("device") or info.get("sku") or ""),
    }


def _udp_send(ip: str, message: dict[str, Any], timeout: float = DEFAULT_TIMEOUT) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(timeout)
        sock.sendto(json.dumps(message).encode("utf-8"), (ip, CONTROL_PORT))
    except OSError as exc:
        raise ProviderError(
            f"could not reach the Govee device at {ip} on UDP {CONTROL_PORT}: {exc}",
            "check the address, that the lamp is on the same LAN, and that LAN Control "
            "is enabled for it in the Govee Home app",
        ) from exc
    finally:
        sock.close()


def parse_lan_status(data: bytes) -> dict[str, Any] | None:
    """One ``devStatus`` answer → NAVIG's normalized state; None for any other packet."""
    try:
        message = json.loads(data.decode("utf-8", "replace"))["msg"]
        if message["cmd"] != "devStatus":
            return None
        info = message["data"]
        power = "on" if int(info["onOff"]) else "off"
        attributes: dict[str, Any] = {"brightness_pct": int(info["brightness"])}
        kelvin = int(info.get("colorTemInKelvin") or 0)
        color = info.get("color") or {}
        if kelvin:
            attributes["color_temp_kelvin"] = kelvin
        elif color:
            attributes["color"] = "#" + "".join(f"{int(color[part]) & 255:02x}" for part in "rgb")
    except (KeyError, TypeError, ValueError):
        return None
    return {"power": power, "state": power, "online": True, "attributes": attributes}


def lan_status(ip: str, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Ask one light how it is. Asked twice, because a UDP packet can be lost."""
    question = {"msg": {"cmd": "devStatus", "data": {}}}
    with _LISTENING, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("", LISTEN_PORT))
        except OSError as exc:
            raise ProviderError(f"UDP port {LISTEN_PORT} is in use on this machine",
                                "another Govee program is listening; try again") from exc
        for _ in range(2):
            _udp_send(ip, question)
            end = time.monotonic() + timeout / 2
            while (left := end - time.monotonic()) > 0:
                sock.settimeout(left)
                try:
                    data, sender = sock.recvfrom(4096)
                except OSError:  # no answer in time, or the light refused the packet
                    break
                answer = parse_lan_status(data) if sender[0] == ip else None
                if answer is not None:
                    return answer
    raise ProviderError(f"the Govee light at {ip} did not answer",
                        "check that it has power, and that LAN Control is on for it in the "
                        "Govee Home app")


def lan_turn(ip: str, on: bool) -> None:
    _udp_send(ip, {"msg": {"cmd": "turn", "data": {"value": 1 if on else 0}}})


def lan_brightness(ip: str, percent: int) -> None:
    _udp_send(ip, {"msg": {"cmd": "brightness",
                           "data": {"value": max(0, min(100, int(percent)))}}})


def lan_color(ip: str, red: int, green: int, blue: int) -> None:
    _udp_send(ip, {"msg": {"cmd": "colorwc", "data": {
        "color": {"r": red, "g": green, "b": blue}, "colorTemInKelvin": 0}}})


def lan_color_temp(ip: str, kelvin: int) -> None:
    _udp_send(ip, {"msg": {"cmd": "colorwc", "data": {
        "color": {"r": 0, "g": 0, "b": 0},
        "colorTemInKelvin": max(2000, min(9000, int(kelvin)))}}})


# ── cloud API ────────────────────────────────────────────────────────────


def _cloud_request(path: str, key: str, *, body: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = base.http_json(
        f"{CLOUD_BASE}{path}",
        method="POST" if body is not None else "GET",
        headers={"Govee-API-Key": key},
        body=body,
        service="the Govee cloud",
        hint=CLOUD_HINT,
    )
    return payload if isinstance(payload, dict) else {}


def cloud_devices(key: str) -> list[dict[str, Any]]:
    payload = _cloud_request("/devices", key)
    devices: list[dict[str, Any]] = []
    for item in payload.get("data") or []:
        if not isinstance(item, dict):
            continue
        devices.append({
            "device": str(item.get("device") or ""),
            "model": str(item.get("model") or ""),
            "name": str(item.get("deviceName") or item.get("device") or ""),
            "retrievable": item.get("retrievable"),
        })
    return devices


def cloud_state(key: str, device_id: str, model: str) -> dict[str, Any]:
    import urllib.parse  # noqa: PLC0415 - used only here

    query = urllib.parse.urlencode({"device": device_id, "model": model})
    return _cloud_request(f"/devices/state?{query}", key)


def cloud_control(key: str, device_id: str, model: str, command: dict[str, Any]) -> dict[str, Any]:
    return _cloud_request("/devices/control", key, body={
        "device": device_id, "model": model, "cmd": command})


def normalize_cloud_state(payload: dict[str, Any]) -> dict[str, Any]:
    """Govee's ``properties`` list → NAVIG's normalized state shape."""
    data = payload.get("data")
    rows: list[dict[str, Any]] = []
    if isinstance(data, dict):
        rows = [data]
    elif isinstance(data, list):
        rows = [row for row in data if isinstance(row, dict)]
    normalized: dict[str, Any] = {
        "power": "unknown",
        "online": None,
        "attributes": {},
        "state": "unknown",
    }
    for row in rows:
        for item in row.get("properties") or []:
            if not isinstance(item, dict):
                continue
            if "online" in item:
                normalized["online"] = bool(item["online"])
            if "powerState" in item:
                normalized["power"] = str(item["powerState"]).lower()
            for source, target in (("brightness", "brightness_pct"),
                                   ("colorTem", "color_temp_kelvin")):
                if source in item:
                    try:
                        normalized["attributes"][target] = int(item[source])
                    except (TypeError, ValueError):
                        continue
    normalized["state"] = normalized["power"]
    return normalized


# ── provider interface ───────────────────────────────────────────────────


def _address(device: Any) -> str:
    return str(getattr(device, "address", "") or "").strip()


def _cloud_ids(device: Any) -> tuple[str, str]:
    device_id = str(getattr(device, "dev_id", "") or "").strip()
    model = str(getattr(device, "model", "") or "").strip()
    if not (device_id and model):
        raise NotConfigured(
            f"device {getattr(device, 'id', '?')!r} has no cloud device id + model",
            "run `navig home import --from govee` to fill them, or add --dev-id and --model",
        )
    return device_id, model


def _key() -> str:
    key = base.govee_key()
    if not key:
        raise NotConfigured("no Govee API key is configured", CLOUD_HINT)
    return key


def state(device: Any) -> dict[str, Any]:
    address = _address(device)
    if address:
        return lan_status(address)
    key = _key()
    device_id, model = _cloud_ids(device)
    return normalize_cloud_state(cloud_state(key, device_id, model))


def power(device: Any, on: bool) -> dict[str, Any]:
    address = _address(device)
    if address:
        lan_turn(address, on)
        return {"provider": "govee", "via": "lan", "address": address, "power": on}
    key = _key()
    device_id, model = _cloud_ids(device)
    cloud_control(key, device_id, model, {"name": "turn", "value": "on" if on else "off"})
    return {"provider": "govee", "via": "cloud", "device": device_id, "power": on}


def toggle(device: Any) -> dict[str, Any]:
    return power(device, state(device)["power"] != "on")


def _set_lan(address: str, command: dict[str, Any]) -> list[str]:
    sent: list[str] = []
    if "power" in command:
        lan_turn(address, bool(command["power"]))
        sent.append("power")
    if "brightness" in command:
        lan_brightness(address, int(command["brightness"]))
        sent.append("brightness")
    if "color" in command:
        try:
            red, green, blue = base.parse_hex_color(str(command["color"]))
        except ValueError as exc:
            raise ProviderError(str(exc), "use #rrggbb, e.g. #ff8800") from exc
        lan_color(address, red, green, blue)
        sent.append("color")
    if "color_temp" in command:
        lan_color_temp(address, int(command["color_temp"]))
        sent.append("color_temp")
    return sent


def _set_cloud(key: str, device_id: str, model: str,
               command: dict[str, Any]) -> list[str]:
    sent: list[str] = []
    if "power" in command:
        cloud_control(key, device_id, model,
                      {"name": "turn", "value": "on" if command["power"] else "off"})
        sent.append("power")
    if "brightness" in command:
        cloud_control(key, device_id, model,
                      {"name": "brightness", "value": max(0, min(100,
                                                             int(command["brightness"])))})
        sent.append("brightness")
    if "color" in command:
        try:
            red, green, blue = base.parse_hex_color(str(command["color"]))
        except ValueError as exc:
            raise ProviderError(str(exc), "use #rrggbb, e.g. #ff8800") from exc
        cloud_control(key, device_id, model,
                      {"name": "color", "value": {"r": red, "g": green, "b": blue}})
        sent.append("color")
    if "color_temp" in command:
        cloud_control(key, device_id, model,
                      {"name": "colorTem",
                       "value": max(2000, min(9000, int(command["color_temp"])))})
        sent.append("color_temp")
    return sent


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    supported = {"power", "brightness", "color", "color_temp"}
    unsupported = sorted(set(command) - supported)
    if unsupported:
        raise ProviderError(
            f"the Govee provider cannot set: {', '.join(unsupported)}",
            f"Govee supports {', '.join(sorted(supported))}",
        )
    address = _address(device)
    if address:
        sent = _set_lan(address, command)
        if not sent:
            raise ProviderError("nothing to set", "e.g. `navig home set <id> brightness=40`")
        return {"provider": "govee", "via": "lan", "address": address, "sent": sent}
    key = _key()
    device_id, model = _cloud_ids(device)
    sent = _set_cloud(key, device_id, model, command)
    if not sent:
        raise ProviderError("nothing to set", "e.g. `navig home set <id> brightness=40`")
    return {"provider": "govee", "via": "cloud", "device": device_id, "sent": sent}


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    raise ProviderError("a Govee lamp is not a vacuum",
                        "point the command at the vacuum's device id")
