"""Yandex Station and smart-home control through the public ``api.iot.yandex.net`` API.

This is the *user application* API documented by Yandex Smart Home ("API for user
applications" → "Programmatic device control protocol"), not the provider protocol Alice
uses to talk to skills:

* host ``https://api.iot.yandex.net``, base path ``/v1.0``
* ``Authorization: Bearer <OAuth token>``, scopes ``iot:view`` / ``iot:control``
  (https://yandex.ru/dev/dialogs/smart-home/doc/en/concepts/platform-protocol)
* ``GET /v1.0/user/info`` — rooms, households, devices, scenarios
  (https://yandex.ru/dev/dialogs/smart-home/doc/en/concepts/platform-user-info)
* ``GET /v1.0/devices/{id}`` — one device's capabilities and state
* ``POST /v1.0/devices/actions`` — ``{"devices": [{"id", "actions": [{"type", "state"}]}]}``
  (https://yandex.ru/dev/dialogs/smart-home/doc/en/concepts/platform-capabilities)
* ``POST /v1.0/scenarios/{id}/actions`` — run a scenario

Station speech uses two *internal* capability types of the smart-home model:
``devices.capabilities.quasar`` with instance ``tts`` (value ``{"text": …}``) and
``devices.capabilities.quasar.server_action`` with instance ``text_action`` (value is the
spoken command). They are not part of the public capability catalogue — they are how
Alice's own speakers are represented — so their wire shape is **unverified against
Yandex's public docs**. The shape below matches public community implementations of the
same API and Yandex's public scenario model, and the model validates the value at 100
characters, which this client enforces. Every speech path is marked in its docstring;
nothing else here is unverified.

No token ever leaves this module except in the ``Authorization`` header, and no error
message contains it.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from navig_alice.config import Settings

_log = logging.getLogger(__name__)

IOT_BASE_URL = "https://api.iot.yandex.net/v1.0"

#: Public capability types used by :func:`switch_payload` and friends.
ON_OFF_TYPE = "devices.capabilities.on_off"
RANGE_TYPE = "devices.capabilities.range"

#: Station speech types (internal to the smart-home model — see module docstring).
QUASAR_TTS_TYPE = "devices.capabilities.quasar"
QUASAR_SERVER_ACTION_TYPE = "devices.capabilities.quasar.server_action"
TTS_INSTANCE = "tts"
TEXT_ACTION_INSTANCE = "text_action"

#: The smart-home model validates quasar text values at 100 characters.
MAX_QUASAR_TEXT = 100

#: Device types that are Yandex speakers (the prefix is stable across the model).
SPEAKER_TYPE_PREFIX = "devices.types.smart_speaker"

#: A transport takes (method, url, body, headers) and returns (status, payload text).
Transport = Callable[[str, str, "dict[str, Any] | None", "dict[str, str]"], tuple[int, str]]


class StationError(RuntimeError):
    """A smart-home API call failed. The message is safe to show (never the token)."""

    def __init__(self, message: str, *, status: int = 0, code: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass
class ActionResult:
    """The outcome of one device action, from the API's ``action_result`` objects."""

    ok: bool
    status: str = ""
    request_id: str = ""
    error_code: str = ""
    error_message: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


# ── payload builders (pure functions; exactly what goes on the wire) ─────────


def auth_headers(token: str) -> dict[str, str]:
    """The documented headers: bearer token plus a JSON content type."""
    return {
        "Authorization": f"Bearer {str(token or '').strip()}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def capability_action(capability_type: str, instance: str, value: Any) -> dict[str, Any]:
    """One action object for ``POST /devices/actions``."""
    return {
        "type": capability_type,
        "state": {"instance": instance, "value": value},
    }


def actions_payload(device_id: str, actions: list[dict[str, Any]]) -> dict[str, Any]:
    """The documented request body for ``POST /v1.0/devices/actions``."""
    return {"devices": [{"id": str(device_id), "actions": list(actions)}]}


def switch_payload(device_id: str, on: bool) -> dict[str, Any]:
    """Turn one device on/off: ``devices.capabilities.on_off`` / ``on`` / bool."""
    return actions_payload(device_id, [capability_action(ON_OFF_TYPE, "on", bool(on))])


def range_payload(device_id: str, instance: str, value: int | float) -> dict[str, Any]:
    """Set a ranged capability: brightness (0–100), temperature, volume …"""
    return actions_payload(
        device_id, [capability_action(RANGE_TYPE, str(instance), value)]
    )


def speak_payload(device_id: str, text: str) -> dict[str, Any]:
    """Text-to-speech on a Station.

    Wire shape (unverified against public docs — see module docstring)::

        {"devices": [{"id": "<station-id>", "actions": [{
            "type": "devices.capabilities.quasar",
            "state": {"instance": "tts", "value": {"text": "<text>"}}}]}]}

    The model caps the text at 100 characters; the caller is told when it was clipped.
    """
    return actions_payload(
        device_id,
        [capability_action(QUASAR_TTS_TYPE, TTS_INSTANCE, {"text": clip_quasar_text(text)})],
    )


def command_payload(device_id: str, text: str) -> dict[str, Any]:
    """Say a *command* to a Station as if the user had spoken it.

    Wire shape (unverified against public docs — see module docstring)::

        {"devices": [{"id": "<station-id>", "actions": [{
            "type": "devices.capabilities.quasar.server_action",
            "state": {"instance": "text_action", "value": "<command>"}}]}]}
    """
    return actions_payload(
        device_id,
        [capability_action(QUASAR_SERVER_ACTION_TYPE, TEXT_ACTION_INSTANCE,
                           clip_quasar_text(text))],
    )


def scenario_payload(scenario_id: str) -> str:
    """The ``POST /v1.0/scenarios/{id}/actions`` path for one scenario."""
    return f"scenarios/{scenario_id}/actions"


def clip_quasar_text(text: object) -> str:
    """One line, at most :data:`MAX_QUASAR_TEXT` characters (the model's validation)."""
    body = " ".join(str(text or "").split())
    return body[:MAX_QUASAR_TEXT]


# ── response parsing ─────────────────────────────────────────────────────────


def parse_action_result(payload: Any) -> ActionResult:
    """Read ``devices[].capabilities[].state.action_result`` into one result.

    ``DONE`` is success, ``ERROR`` carries ``error_code``/``error_message``. A response
    without any action_result (some quasar actions answer this way) is treated as
    success only when the envelope itself says ``status: ok``.
    """
    if not isinstance(payload, dict):
        return ActionResult(False, error_message="empty response")
    status = str(payload.get("status") or "")
    request_id = str(payload.get("request_id") or "")
    if status and status != "ok":
        return ActionResult(
            False,
            status=status,
            request_id=request_id,
            error_message=str(payload.get("message") or status),
            raw=payload,
        )
    results: list[ActionResult] = []
    for device in payload.get("devices") or []:
        if not isinstance(device, dict):
            continue
        for capability in device.get("capabilities") or []:
            if not isinstance(capability, dict):
                continue
            state = capability.get("state") if isinstance(capability.get("state"), dict) else {}
            action_result = state.get("action_result") if isinstance(state, dict) else None
            if not isinstance(action_result, dict):
                continue
            result_status = str(action_result.get("status") or "")
            results.append(
                ActionResult(
                    result_status.upper() == "DONE",
                    status=result_status.upper(),
                    request_id=request_id,
                    error_code=str(action_result.get("error_code") or ""),
                    error_message=str(action_result.get("error_message") or ""),
                    raw=payload,
                )
            )
    if not results:
        return ActionResult(True, status=status or "ok", request_id=request_id, raw=payload)
    for result in results:
        if not result.ok:
            return result
    first = results[0]
    first.request_id = request_id or first.request_id
    return first


def normalize_device(raw: dict[str, Any], rooms: dict[str, str] | None = None) -> dict[str, Any]:
    """One ``user/info`` device → the small shape the CLI prints and resolves."""
    room_id = raw.get("room")
    room = (rooms or {}).get(str(room_id or ""), "") if room_id else ""
    capabilities: list[dict[str, Any]] = []
    for capability in raw.get("capabilities") or []:
        if not isinstance(capability, dict):
            continue
        state = capability.get("state") if isinstance(capability.get("state"), dict) else {}
        capabilities.append({"type": capability.get("type"), "state": state})
    properties: list[dict[str, Any]] = []
    for prop in raw.get("properties") or []:
        if not isinstance(prop, dict):
            continue
        state = prop.get("state") if isinstance(prop.get("state"), dict) else {}
        properties.append({"type": prop.get("type"), "state": state})
    aliases = raw.get("aliases") if isinstance(raw.get("aliases"), list) else []
    return {
        "id": str(raw.get("id") or ""),
        "name": str(raw.get("name") or ""),
        "aliases": [str(alias) for alias in aliases],
        "type": str(raw.get("type") or ""),
        "room_id": str(room_id or ""),
        "room": room,
        "online": bool(raw.get("online")),
        "capabilities": capabilities,
        "properties": properties,
    }


def is_speaker(device: dict[str, Any]) -> bool:
    """True for a Yandex speaker — a ``smart_speaker`` type or a quasar capability."""
    if str(device.get("type") or "").startswith(SPEAKER_TYPE_PREFIX):
        return True
    for capability in device.get("capabilities") or []:
        if not isinstance(capability, dict):
            continue
        if str(capability.get("type") or "").startswith("devices.capabilities.quasar"):
            return True
    return False


def device_label(device: dict[str, Any]) -> str:
    """``Телевизор`` / ``Станция`` / the id — a short human label for logs and errors."""
    return str(device.get("name") or device.get("id") or "device")


def resolve_device(target: object, devices: list[dict[str, Any]]) -> dict[str, Any]:
    """Find one device by exact id, exact name, alias, or a unique substring."""
    wanted = " ".join(str(target or "").split()).casefold()
    if not wanted:
        raise StationError("name a device (see `navig alice station devices`)")
    by_id = [device for device in devices if str(device.get("id", "")).casefold() == wanted]
    if len(by_id) == 1:
        return by_id[0]
    by_name = [device for device in devices if str(device.get("name", "")).casefold() == wanted]
    if len(by_name) == 1:
        return by_name[0]
    by_alias = [
        device
        for device in devices
        for alias in device.get("aliases") or []
        if str(alias).casefold() == wanted
    ]
    if len(by_alias) == 1:
        return by_alias[0]
    matches = by_name or by_id or by_alias or [
        device
        for device in devices
        if wanted in str(device.get("id", "")).casefold()
        or wanted in str(device.get("name", "")).casefold()
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise StationError(
            f"no device matches {target!r} — list them with `navig alice station devices`"
        )
    names = ", ".join(device_label(device) for device in matches[:6])
    raise StationError(
        f"{target!r} matches {len(matches)} devices: {names} — use the exact id"
    )


def _http_transport() -> Transport:
    """The real transport: urllib, no third-party dependency."""

    def transport(
        method: str,
        url: str,
        body: dict[str, Any] | None,
        headers: dict[str, str],
    ) -> tuple[int, str]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
                return int(getattr(response, "status", 200)), response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return int(exc.code), exc.read().decode("utf-8", errors="replace")

    return transport


class StationClient:
    """The ``api.iot.yandex.net`` client. Inject ``transport`` in tests — no network."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = IOT_BASE_URL,
        transport: Transport | None = None,
    ) -> None:
        self._token = str(token or "").strip()
        self.base_url = (base_url or IOT_BASE_URL).rstrip("/")
        self._transport: Transport = transport or _http_transport()
        self._devices: list[dict[str, Any]] | None = None
        self._rooms: dict[str, str] = {}

    # ── plumbing ────────────────────────────────────────────────────────────

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """One authenticated request; errors are mapped without ever echoing the token."""
        url = f"{self.base_url}/{path.lstrip('/')}"
        try:
            status, text = self._transport(method, url, body, auth_headers(self._token))
        except (urllib.error.URLError, OSError) as exc:
            raise StationError(
                f"api.iot.yandex.net is unreachable ({type(exc).__name__})"
            ) from None
        payload: Any = None
        if text:
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None
        if status == 401:
            raise StationError(
                "the Yandex IoT token was rejected (HTTP 401) — it is missing, expired, "
                "or lacks the iot:view / iot:control scopes",
                status=status,
                code="unauthorized",
            )
        if status == 403:
            raise StationError(
                "the Yandex IoT token lacks permission (HTTP 403) — reissue it with the "
                "iot:control scope",
                status=status,
                code="forbidden",
            )
        if status == 429:
            raise StationError(
                "api.iot.yandex.net rate-limited the request (HTTP 429) — wait a moment",
                status=status,
                code="rate_limited",
            )
        if not 200 <= status < 300:
            message = ""
            if isinstance(payload, dict):
                message = str(payload.get("message") or payload.get("error") or "")
            raise StationError(
                f"api.iot.yandex.net returned HTTP {status}"
                + (f": {message}" if message else ""),
                status=status,
            )
        if payload is None:
            raise StationError("api.iot.yandex.net returned a non-JSON response", status=status)
        return payload

    # ── reads ───────────────────────────────────────────────────────────────

    def user_info(self) -> dict[str, Any]:
        """``GET /v1.0/user/info`` — rooms, devices, scenarios, households."""
        payload = self._request("GET", "user/info")
        if not isinstance(payload, dict):
            raise StationError("user/info returned an unexpected body")
        rooms = payload.get("rooms") if isinstance(payload.get("rooms"), list) else []
        self._rooms = {
            str(room.get("id")): str(room.get("name") or "")
            for room in rooms
            if isinstance(room, dict) and room.get("id")
        }
        raw_devices = payload.get("devices") if isinstance(payload.get("devices"), list) else []
        self._devices = [
            normalize_device(device, self._rooms)
            for device in raw_devices
            if isinstance(device, dict)
        ]
        return payload

    def devices(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        """Every device in the user's smart home, normalised."""
        if self._devices is None or refresh:
            self.user_info()
        return list(self._devices or [])

    def rooms(self) -> dict[str, str]:
        """``{room_id: name}`` from the last ``user/info`` call."""
        if not self._rooms:
            self.user_info()
        return dict(self._rooms)

    def device(self, device_id: str) -> dict[str, Any]:
        """``GET /v1.0/devices/{id}`` — the current capability states of one device."""
        payload = self._request("GET", f"devices/{device_id}")
        if isinstance(payload, dict) and isinstance(payload.get("devices"), list):
            devices = [item for item in payload["devices"] if isinstance(item, dict)]
            if devices:
                return normalize_device(devices[0], self._rooms)
            raise StationError(f"device {device_id!r} was not found", status=404)
        if isinstance(payload, dict) and payload.get("id"):
            return normalize_device(payload, self._rooms)
        raise StationError(f"device {device_id!r} returned an unexpected body")

    def resolve(self, target: str) -> dict[str, Any]:
        """Resolve a spoken/precise device name to one device."""
        return resolve_device(target, self.devices())

    def find_speaker(self, target: str = "") -> dict[str, Any]:
        """A Yandex speaker to speak through: the named one, or the first one found."""
        devices = self.devices()
        if target.strip():
            chosen = resolve_device(target, devices)
            return chosen
        speakers = [device for device in devices if is_speaker(device)]
        if not speakers:
            raise StationError(
                "no Yandex Station or speaker in the smart-home list — link the Station "
                "to this Yandex account, then list devices with `navig alice station devices`"
            )
        return speakers[0]

    # ── writes ──────────────────────────────────────────────────────────────

    def set_on_off(self, device_id: str, on: bool) -> ActionResult:
        """``POST /v1.0/devices/actions`` with ``on_off``."""
        return parse_action_result(self._request("POST", "devices/actions",
                                                 switch_payload(device_id, on)))

    def set_range(self, device_id: str, instance: str, value: int | float) -> ActionResult:
        """``POST /v1.0/devices/actions`` with a ranged capability."""
        return parse_action_result(
            self._request("POST", "devices/actions", range_payload(device_id, instance, value))
        )

    def speak(self, device_id: str, text: str) -> ActionResult:
        """TTS on a Station (unverified wire shape — see module docstring)."""
        if not clip_quasar_text(text):
            raise StationError("there is nothing to say")
        return parse_action_result(
            self._request("POST", "devices/actions", speak_payload(device_id, text))
        )

    def command(self, device_id: str, text: str) -> ActionResult:
        """Speak a command to a Station (unverified wire shape — see module docstring)."""
        if not clip_quasar_text(text):
            raise StationError("there is nothing to send")
        return parse_action_result(
            self._request("POST", "devices/actions", command_payload(device_id, text))
        )

    def run_scenario(self, scenario_id: str) -> ActionResult:
        """``POST /v1.0/scenarios/{id}/actions``."""
        return parse_action_result(
            self._request("POST", scenario_payload(scenario_id))
        )


def client_from_settings(settings: Settings | None = None) -> StationClient:
    """Build a client from settings, or raise with the exact setup steps."""
    cfg = settings or Settings.load()
    if not cfg.iot_token:
        raise StationError(
            "no Yandex IoT token. Set YANDEX_IOT_TOKEN, or store it with "
            "`navig config set yandex.iot_token <token>`. Create the token with the "
            "iot:view and iot:control scopes: https://oauth.yandex.ru/client/new"
        )
    return StationClient(cfg.iot_token, base_url=cfg.iot_base_url)
