"""Home Assistant REST — the universal provider and the clean Alexa/Matter bridge.

One long-lived token exposes every brand HA already knows (Govee, Hue, WiZ, Tuya via
HA integrations, Matter) as a service call. NAVIG maps its own vocabulary onto HA's
domains and services here; nothing about this provider is brand-specific.
"""

from __future__ import annotations

from typing import Any

from navig_home.errors import NotConfigured
from navig_home.providers import base
from navig_home.providers.base import ProviderError, Readiness

AUTH_HINT = (
    "create a long-lived token in Home Assistant: profile → Security → Long-lived access "
    "tokens; then set HA_URL and HA_TOKEN (or navig config homeassistant.url/.token)"
)

#: Domains this provider controls. Anything else in the inventory is a configuration error.
DOMAINS = ("light", "switch", "fan", "climate", "vacuum", "humidifier", "scene",
           "media_player", "input_boolean")

#: Domain → (turn_on service, turn_off service). ``homeassistant`` is the generic fallback.
_TURN_SERVICES: dict[str, tuple[str, str]] = {
    "light": ("light.turn_on", "light.turn_off"),
    "switch": ("switch.turn_on", "switch.turn_off"),
    "fan": ("fan.turn_on", "fan.turn_off"),
    "climate": ("climate.turn_on", "climate.turn_off"),
    "humidifier": ("humidifier.turn_on", "humidifier.turn_off"),
    "media_player": ("media_player.turn_on", "media_player.turn_off"),
    "input_boolean": ("input_boolean.turn_on", "input_boolean.turn_off"),
    "vacuum": ("vacuum.start", "vacuum.stop"),
    "scene": ("scene.turn_on", ""),
}

VACUUM_SERVICES: dict[str, str] = {
    "start": "vacuum.start",
    "pause": "vacuum.pause",
    "stop": "vacuum.stop",
    "dock": "vacuum.return_to_base",
    "spot": "vacuum.clean_spot",
    "locate": "vacuum.locate",
}


def ready() -> Readiness:
    url, token = base.ha_target()
    if url and token:
        return Readiness("ha", True, url, "")
    missing = "HA_URL" if not url else "HA_TOKEN"
    return Readiness(
        "ha",
        False,
        "not configured",
        f"set {missing} (long-lived token) — then any HA entity is controllable",
    )


def configured() -> bool:
    url, token = base.ha_target()
    return bool(url and token)


def _target() -> tuple[str, str]:
    url, token = base.ha_target()
    if not (url and token):
        raise NotConfigured("Home Assistant is not configured", AUTH_HINT)
    return url, token


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def request(path: str, *, method: str = "GET", body: dict[str, Any] | None = None) -> Any:
    url, token = _target()
    return base.http_json(
        f"{url}{path}",
        method=method,
        headers=_headers(token),
        body=body,
        service="Home Assistant",
        hint=AUTH_HINT,
    )


def check() -> dict[str, Any]:
    """Verify the URL and token live (``GET /api/`` answers ``{"message": "API running."}``)."""
    payload = request("/api/")
    if not isinstance(payload, dict) or "message" not in payload:
        raise ProviderError(
            "Home Assistant answered, but not like the REST API",
            "check that HA_URL points at Home Assistant itself, not a dashboard proxy",
        )
    return payload


def entities(domain: str | None = None) -> list[dict[str, Any]]:
    payload = request("/api/states")
    rows = payload if isinstance(payload, list) else []
    if domain:
        prefix = f"{domain}."
        rows = [row for row in rows if str(row.get("entity_id", "")).startswith(prefix)]
    return rows


def call_service(domain: str, service: str, data: dict[str, Any]) -> Any:
    return request(f"/api/services/{domain}/{service}", method="POST", body=data)


def _entity(device: Any) -> str:
    entity = str(getattr(device, "entity_id", "") or "")
    if not entity:
        raise NotConfigured(
            f"device {getattr(device, 'id', '?')!r} has no entity_id",
            "the ha provider addresses entities, e.g. light.desk_lamp",
        )
    return entity


def _domain(device: Any) -> str:
    entity = _entity(device)
    domain = entity.split(".", 1)[0]
    if domain not in DOMAINS:
        raise ProviderError(
            f"Home Assistant domain {domain!r} is not controllable here",
            f"supported domains: {', '.join(DOMAINS)}",
        )
    return domain


def _service_pair(domain: str, on: bool) -> tuple[str, str]:
    pair = _TURN_SERVICES.get(domain)
    if pair is None:
        raise ProviderError(f"Home Assistant domain {domain!r} has no power service",
                            "add a provider that can control it, or remove the device")
    service = pair[0] if on else pair[1]
    if not service:
        raise ProviderError(
            f"Home Assistant cannot turn a {domain} off — a scene is a one-way action",
            "run it with `navig home scene run`; there is no off",
        )
    service_domain, _, service_name = service.partition(".")
    return service_domain, service_name


def state(device: Any) -> dict[str, Any]:
    entity = _entity(device)
    payload = request(f"/api/states/{entity}")
    if not isinstance(payload, dict):
        raise ProviderError(f"Home Assistant returned no state for {entity}",
                            "check the entity id with `navig home import --from ha`")
    return normalize_state(payload)


def normalize_state(payload: dict[str, Any]) -> dict[str, Any]:
    """HA state row → NAVIG's normalized shape (power, measurements, raw attributes)."""
    attributes = payload.get("attributes") or {}
    raw = str(payload.get("state") or "unknown")
    if raw in ("on", "open", "cleaning", "docked", "returning"):
        power = "on"
    elif raw in ("off", "closed", "idle"):
        power = "off"
    elif raw in ("unavailable", "unknown"):
        power = "unknown"
    else:
        power = raw
    normalized: dict[str, Any] = {
        "power": power,
        "state": raw,
        "online": raw != "unavailable",
        "entity_id": payload.get("entity_id", ""),
        "friendly_name": attributes.get("friendly_name", ""),
        "attributes": {},
    }
    details = normalized["attributes"]
    brightness = attributes.get("brightness")
    if isinstance(brightness, (int, float)):
        details["brightness_pct"] = round(float(brightness) / 255 * 100)
    if "color_temp_kelvin" in attributes:
        details["color_temp_kelvin"] = attributes["color_temp_kelvin"]
    elif isinstance(attributes.get("color_temp"), (int, float)) and attributes["color_temp"]:
        details["color_temp_kelvin"] = round(1_000_000 / float(attributes["color_temp"]))
    if isinstance(attributes.get("rgb_color"), (list, tuple)):
        details["rgb_color"] = list(attributes["rgb_color"])
    for source, target in (("temperature", "target_temp"),
                           ("current_temperature", "current_temp"),
                           ("hvac_mode", "mode"),
                           ("fan_mode", "fan"),
                           ("humidity", "humidity"),
                           ("battery_level", "battery"),
                           ("volume_level", "volume")):
        if source in attributes and attributes[source] is not None:
            details[target] = attributes[source]
    return normalized


def power(device: Any, on: bool) -> dict[str, Any]:
    domain = _domain(device)
    entity = _entity(device)
    service_domain, service = _service_pair(domain, on)
    call_service(service_domain, service, {"entity_id": entity})
    return {
        "provider": "ha",
        "entity_id": entity,
        "service": f"{service_domain}.{service}",
        "power": "on" if on else "off",
    }


def toggle(device: Any) -> dict[str, Any]:
    domain = _domain(device)
    entity = _entity(device)
    if domain == "scene":
        raise ProviderError("a scene cannot be toggled — it is a one-way action",
                            "run it with `navig home scene run <name>`")
    if domain == "vacuum":
        raise ProviderError("a vacuum has no toggle",
                            "use `navig home vacuum <id> start|pause|stop|dock`")
    call_service("homeassistant", "toggle", {"entity_id": entity})
    return {"provider": "ha", "entity_id": entity, "service": "homeassistant.toggle"}


def _integral(value: Any, low: int, high: int, label: str) -> int:
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError) as exc:
        raise ProviderError(f"{label} must be a number, got {value!r}") from exc
    if not low <= number <= high:
        raise ProviderError(f"{label} must be between {low} and {high}, got {number}",
                            "adjust the value or the inventory's capability list")
    return number


def _rgb(value: Any) -> list[int]:
    if isinstance(value, (list, tuple)) and len(value) == 3:
        return [int(component) for component in value]
    try:
        return list(base.parse_hex_color(str(value)))
    except ValueError as exc:
        raise ProviderError(str(exc), "use #rrggbb, e.g. #ff8800") from exc


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    """Translate normalized keys into Home Assistant service calls."""
    domain = _domain(device)
    entity = _entity(device)
    calls: list[dict[str, Any]] = []

    def add(service_domain: str, service: str, data: dict[str, Any]) -> None:
        payload = {"entity_id": entity}
        payload.update(data)
        calls.append({"domain": service_domain, "service": service, "data": payload})

    if "power" in command:
        service_domain, service = _service_pair(domain, bool(command["power"]))
        add(service_domain, service, {})

    light_data: dict[str, Any] = {}
    if "brightness" in command:
        level = _integral(command["brightness"], 0, 100, "brightness")
        if domain == "light":
            light_data["brightness_pct"] = level
        elif domain == "fan":
            light_data["percentage"] = level
        else:
            raise ProviderError(f"{domain} has no brightness control",
                                "remove brightness from the command or the capabilities")
    if "color" in command:
        if domain != "light":
            raise ProviderError(f"{domain} has no colour control")
        light_data["rgb_color"] = _rgb(command["color"])
    if "color_temp" in command:
        if domain != "light":
            raise ProviderError(f"{domain} has no colour temperature")
        light_data["color_temp_kelvin"] = _integral(command["color_temp"], 1000, 12000,
                                                    "colour temperature (K)")
    if light_data:
        add("fan" if domain == "fan" else "light", "turn_on", light_data)

    if "target_temp" in command:
        if domain != "climate":
            raise ProviderError(f"{domain} has no target temperature")
        try:
            temperature = round(float(command["target_temp"]), 1)
        except (TypeError, ValueError) as exc:
            raise ProviderError(f"target_temp must be a number, got "
                                f"{command['target_temp']!r}") from exc
        add("climate", "set_temperature", {"temperature": temperature})
    if "mode" in command:
        if domain == "climate":
            add("climate", "set_hvac_mode", {"hvac_mode": str(command["mode"])})
        elif domain == "humidifier":
            add("humidifier", "set_mode", {"mode": str(command["mode"])})
        else:
            raise ProviderError(f"{domain} has no mode")
    if "fan" in command:
        if domain != "climate":
            raise ProviderError(f"{domain} has no fan mode")
        add("climate", "set_fan_mode", {"fan_mode": str(command["fan"])})
    if "humidity" in command:
        if domain != "humidifier":
            raise ProviderError(f"{domain} has no humidity target")
        add("humidifier", "turn_on",
            {"humidity": _integral(command["humidity"], 0, 100, "humidity")})
    if "volume" in command:
        if domain != "media_player":
            raise ProviderError(f"{domain} has no volume")
        try:
            level = float(command["volume"])
        except (TypeError, ValueError) as exc:
            raise ProviderError(f"volume must be 0–1, got {command['volume']!r}") from exc
        if not 0.0 <= level <= 1.0:
            raise ProviderError(f"volume must be 0–1, got {level}")
        add("media_player", "volume_set", {"volume_level": level})
    if "dp" in command:
        raise ProviderError("Home Assistant has no raw datapoints",
                            "dp.<n> is the Tuya escape hatch")

    if not calls:
        raise ProviderError("nothing to set", "e.g. `navig home set <id> brightness=40`")
    for call in calls:
        call_service(call["domain"], call["service"], call["data"])
    return {"provider": "ha", "entity_id": entity, "calls": calls}


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    entity = _entity(device)
    service = VACUUM_SERVICES.get(action)
    if service is None:
        raise ProviderError(f"unknown vacuum action {action!r}",
                            f"one of: {', '.join(VACUUM_SERVICES)}")
    domain, name = service.split(".", 1)
    call_service(domain, name, {"entity_id": entity})
    return {"provider": "ha", "entity_id": entity, "service": service, "action": action}


def speak(text: str, media_player: str, tts: str) -> dict[str, Any]:
    """Speak through Home Assistant's TTS engine on one media player."""
    call_service("tts", "speak", {
        "entity_id": tts,
        "media_player_entity_id": media_player,
        "message": text,
    })
    return {"provider": "ha", "service": "tts.speak", "media_player": media_player, "tts": tts}
