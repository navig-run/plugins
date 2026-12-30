"""navig-lights — your lamps, scriptable, with no cloud round-trip when the LAN is enough.

Three providers, the safe order of preference:

* **lan** — Govee LAN API (UDP multicast discovery on 239.255.255.250:4001, control on port 4003).
  Local, instant, no key; the device must have *LAN Control* enabled in the Govee Home app.
* **cloud** — Govee Developer API (`developer-api.govee.com`) with your own API key: lists every
  device, controls scenes, works off-network. Key lives in env or NAVIG config, never printed.
* **ha** — Home Assistant REST API: the bridge that already knows *every* brand (Govee, Philips Hue,
  WiZ, LIFX, Matter) and is the clean way to expose lamps to Alexa.

Nothing here brute-forces a vendor app or scrapes an account: each provider is a documented API.
"""

from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MULTICAST_GROUP = "239.255.255.250"
DISCOVERY_PORT = 4001
LISTEN_PORT = 4002
CONTROL_PORT = 4003
CLOUD_BASE = "https://developer-api.govee.com/v1"
DEFAULT_TIMEOUT = 3.0


class LightsError(RuntimeError):
    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


@dataclass
class Device:
    key: str
    name: str
    ip: str = ""
    sku: str = ""
    provider: str = "lan"
    meta: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"key": self.key, "name": self.name, "ip": self.ip, "sku": self.sku,
                "provider": self.provider, **(self.meta or {})}


# ── key resolution ─────────────────────────────────────────────────────────


def _load_config() -> dict:
    candidates = []
    override = os.environ.get("NAVIG_CONFIG_DIR", "").strip()
    if override:
        candidates.append(Path(override) / "config.yaml")
    candidates.append(Path.home() / ".navig" / "config.yaml")
    for path in candidates:
        try:
            import yaml  # noqa: PLC0415 - optional, ships with navig core
        except ImportError:  # pragma: no cover
            yaml = None
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if yaml is not None:
            try:
                data = yaml.safe_load(text) or {}
            except Exception:  # noqa: BLE001
                data = {}
            if isinstance(data, dict):
                return data
        return {}
    return {}


def _config_value(key: str) -> str:
    node = _load_config()
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return ""
        node = node[part]
    if isinstance(node, list):
        return str(node[0]) if node else ""
    return str(node) if node is not None else ""


def govee_key() -> str:
    for name in ("NAVIG_GOVEE_API_KEY", "GOVEE_API_KEY"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return _config_value("govee.api_key")


def ha_target() -> tuple[str, str]:
    """Home Assistant base URL and long-lived token."""
    url = os.environ.get("HA_URL", "").strip() or _config_value("homeassistant.url")
    token = os.environ.get("HA_TOKEN", "").strip() or _config_value("homeassistant.token")
    return url.rstrip("/"), token


def masked(value: str) -> str:
    if not value:
        return "(none)"
    if len(value) <= 12:
        return "****"
    return f"{value[:4]}…{value[-4:]}"


# ── Govee LAN ─────────────────────────────────────────────────────────────


def scan_packet() -> bytes:
    return json.dumps({"msg": {"cmd": "scan", "data": {"account_topic": "reserve"}}}).encode()


def scan(timeout: float = DEFAULT_TIMEOUT) -> list[Device]:
    """Multicast scan: every Govee device with LAN Control on answers."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(timeout)
        sock.bind(("", LISTEN_PORT))
        sock.sendto(scan_packet(), (MULTICAST_GROUP, DISCOVERY_PORT))
        devices: dict[str, Device] = {}
        while True:
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                break
            try:
                payload = json.loads(data.decode("utf-8", "replace"))
            except ValueError:
                continue
            msg = payload.get("msg") or {}
            info = msg.get("data") or {}
            ip = str(info.get("ip") or addr[0])
            sku = str(info.get("sku") or "")
            if ip and ip not in devices:
                devices[ip] = Device(key=f"lan:{ip}", name=info.get("device") or sku or ip,
                                     ip=ip, sku=sku, provider="lan",
                                     meta={k: v for k, v in info.items() if k not in ("ip", "device", "sku")})
        return list(devices.values())
    finally:
        sock.close()


def _udp_send(ip: str, message: dict[str, Any], timeout: float = 2.0) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(timeout)
        sock.sendto(json.dumps(message).encode(), (ip, CONTROL_PORT))
    except OSError as exc:
        raise LightsError(f"could not reach {ip} on UDP {CONTROL_PORT}: {exc}") from exc
    finally:
        sock.close()


def lan_turn(ip: str, on: bool) -> None:
    _udp_send(ip, {"msg": {"cmd": "turn", "data": {"value": 1 if on else 0}}})


def lan_brightness(ip: str, percent: int) -> None:
    _udp_send(ip, {"msg": {"cmd": "brightness", "data": {"value": max(0, min(100, int(percent)))}}})


def lan_color(ip: str, red: int, green: int, blue: int) -> None:
    _udp_send(ip, {"msg": {"cmd": "colorwc", "data": {
        "color": {"r": red, "g": green, "b": blue}, "colorTemInKelvin": 0}}})


def lan_temperature(ip: str, kelvin: int) -> None:
    _udp_send(ip, {"msg": {"cmd": "colorwc", "data": {
        "color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": max(2000, min(9000, int(kelvin)))}}})


def parse_hex_color(value: str) -> tuple[int, int, int]:
    text = str(value or "").strip().lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6:
        raise LightsError(f"not a colour: {value!r}", "use #rrggbb, e.g. #ff8800")
    try:
        return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
    except ValueError:
        raise LightsError(f"not a colour: {value!r}", "use #rrggbb, e.g. #ff8800") from None


# ── Govee cloud ───────────────────────────────────────────────────────────


def _cloud_request(path: str, key: str, *, body: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"{CLOUD_BASE}{path}"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url, data=data, method="POST" if body is not None else "GET",
        headers={"Govee-API-Key": key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - fixed host
            return json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except (OSError, ValueError):
            detail = ""
        if exc.code in (401, 403):
            raise LightsError(f"Govee cloud rejected the API key ({masked(key)})",
                              "create a key at https://developer.govee.com") from None
        raise LightsError(f"Govee cloud error {exc.code}: {detail}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise LightsError(f"could not reach the Govee cloud: {str(exc)[:160]}") from None


def cloud_devices(key: str) -> list[Device]:
    payload = _cloud_request("/devices", key)
    devices: list[Device] = []
    for item in payload.get("data") or []:
        sku = str(item.get("device") or "")
        devices.append(Device(key=f"cloud:{sku}", name=str(item.get("deviceName") or sku),
                              sku=str(item.get("model") or ""), provider="cloud",
                              meta={"device": sku, "model": item.get("model"),
                                    "retrievable": item.get("retrievable")}))
    return devices


def cloud_control(key: str, device: str, model: str, cmd: dict[str, Any]) -> None:
    _cloud_request("/devices/control", key, body={"device": device, "model": model, "cmd": cmd})


def cloud_turn(key: str, device: str, model: str, on: bool) -> None:
    cloud_control(key, device, model, {"name": "turn", "value": "on" if on else "off"})


def cloud_brightness(key: str, device: str, model: str, percent: int) -> None:
    cloud_control(key, device, model, {"name": "brightness",
                                       "value": max(0, min(100, int(percent)))})


def cloud_color(key: str, device: str, model: str, red: int, green: int, blue: int) -> None:
    cloud_control(key, device, model, {"name": "color", "value": {"r": red, "g": green, "b": blue}})


def cloud_temperature(key: str, device: str, model: str, kelvin: int) -> None:
    cloud_control(key, device, model, {"name": "colorTem",
                                       "value": max(2000, min(9000, int(kelvin)))})


def cloud_scenes(key: str, device: str, model: str) -> list[dict[str, Any]]:
    payload = _cloud_request(
        f"/devices/scenes?device={urllib.parse.quote(device)}&model={urllib.parse.quote(model)}", key)
    return list((payload.get("data") or {}).get("scenes") or [])


def cloud_scene(key: str, device: str, model: str, scene_id: int) -> None:
    cloud_control(key, device, model, {"name": "scene", "value": {"sceneId": int(scene_id)}})


# ── Home Assistant ────────────────────────────────────────────────────────


def _ha_request(url: str, token: str, path: str, *, body: dict[str, Any] | None = None) -> Any:
    request = urllib.request.Request(
        f"{url}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        method="POST" if body is not None else "GET",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - operator's HA
            return json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise LightsError("Home Assistant rejected the token",
                              "create a long-lived token in your HA profile") from None
        raise LightsError(f"Home Assistant error {exc.code}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise LightsError(f"could not reach Home Assistant at {url}: {str(exc)[:160]}") from None


def ha_lights(url: str, token: str) -> list[Device]:
    states = _ha_request(url, token, "/api/states")
    devices: list[Device] = []
    for state in states or []:
        entity = str(state.get("entity_id") or "")
        if not entity.startswith("light."):
            continue
        attributes = state.get("attributes") or {}
        devices.append(Device(key=f"ha:{entity}", name=str(attributes.get("friendly_name") or entity),
                              provider="ha", meta={"entity_id": entity, "state": state.get("state")}))
    return devices


def ha_service(url: str, token: str, entity_id: str, **data: Any) -> None:
    payload = {"entity_id": entity_id}
    payload.update({k: v for k, v in data.items() if v is not None})
    _ha_request(url, token, "/api/services/light/turn_on", body=payload)


# ── provider selection and target resolution ──────────────────────────────


def providers() -> dict[str, bool]:
    url, token = ha_target()
    return {"lan": True, "cloud": bool(govee_key()), "ha": bool(url and token)}


def resolve(target: str, devices: list[Device]) -> Device:
    """Find one device by exact key, ip, name (case-insensitive), or unique substring."""
    wanted = str(target or "").strip().lower()
    if not wanted:
        raise LightsError("name a light (or --all)", "run `navig lights discover` first")
    for device in devices:
        if device.key.lower() == wanted:
            return device
    matches = [d for d in devices if d.ip == wanted or d.name.lower() == wanted]
    if len(matches) == 1:
        return matches[0]
    matches = [d for d in devices if wanted in d.name.lower() or wanted in d.key.lower()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise LightsError(f"no light matches {target!r}", "list devices with `navig lights discover`")
    names = ", ".join(d.name for d in matches[:5])
    raise LightsError(f"{target!r} matches {len(matches)} lights: {names}", "be more specific or use the key")


def status() -> dict[str, Any]:
    url, token = ha_target()
    return {"providers": {"lan": True, "cloud": bool(govee_key()), "ha": bool(url and token)},
            "govee_key": masked(govee_key()), "home_assistant": url or "(not configured)"}
