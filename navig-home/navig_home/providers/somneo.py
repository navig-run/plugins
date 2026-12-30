"""Philips Somneo wake-up light — the verified local HTTPS JSON API, stdlib only.

The HF3670/HF3672-class Somneo serves JSON at ``https://<ip>/di/v1/products/1/`` with a
**self-signed certificate** (so TLS verification is deliberately skipped on the local
link). The useful resources, all GET/PUT JSON:

======================  ===========================================================
``wulgt``               light: ``onoff``, ``ngtlt`` (night light), ``ltlvl`` (0–25)
``wusts``               status: ``wusts`` (state code), ``dspon``/``brght`` (display)
``wusrd``               sensors: ``mstmp``, ``msrhu``, ``mslux``, ``mssnd``
``wualm/aenvs``         alarm enable/visibility arrays
``wualm/aalms``         alarm hour/minute/day bitmask arrays
``wualm/prfwu``         alarm profile: time/days and light curve/sound/level
``wualm/alctr``         dismiss/snooze a running alarm
``wudsk``               sunset (dusk) simulation
``wuply``               audio player (FM presets / aux)
``files/lightthemes``   the curve names → ``ctype`` indices
======================  ===========================================================

Not every HF35xx/HF36xx model answers this API. NAVIG therefore **probes** the device
(``GET wusts``, certificate not verified) and decides per model: the HF3670/HF3672 class
is treated as supported; any model that answers is used but marked unverified; a model
that does not answer gets an honest boundary and the fallback route (smart plug / IR
blaster / the Somneo app). Nothing is faked, and no third-party package is required.

Sources: the public ``homebridge-somneo`` and ``pysomneo`` projects document these exact
endpoints; this module is a clean-room stdlib implementation.
"""

from __future__ import annotations

import datetime
import json
import socket
import ssl
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Callable

from navig_home.errors import NotConfigured
from navig_home.providers.base import ProviderError, Readiness

BASE_PATH = "/di/v1/products/1/"
DESCRIPTION_PATH = "/upnp/description.xml"
DEFAULT_TIMEOUT = 6.0

#: Models whose local API is reported working by the public projects.
KNOWN_GOOD_MODELS = ("HF3670", "HF3671", "HF3672")
#: Older family: the API may exist, but treat it as unverified until the probe answers.
UNVERIFIED_MODELS = ("HF3650", "HF3651", "HF3652")
FALLBACK_HINT = (
    "this model does not expose the local JSON API: use a smart plug for power, an IR "
    "blaster for the light, or automate the Somneo app (navig mobile adb) — the wake "
    "orchestration still works with lamps only"
)

STATUS = {
    1: "off", 2: "switching-off", 257: "light-on", 264: "sunset", 265: "sunset",
    776: "sunset", 777: "sunset", 2321: "snooze", 2309: "wake-up", 2817: "on",
}

#: Day bits used by the Somneo's ``daynm`` parameter.
DAY_BITS = {"mon": 2, "tue": 4, "wed": 8, "thu": 16, "fri": 32, "sat": 64, "sun": 128}
DAY_GROUPS = {"mon": 2, "tue": 4, "wed": 8, "thu": 16, "fri": 32, "sat": 64, "sun": 128,
              "workdays": 62, "weekend": 192, "daily": 254, "everyday": 254,
              "tomorrow": 0}
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

CURVES = {
    "sunny day": "sunny day", "sunny": "sunny day",
    "island red": "island red", "red": "island red",
    "nordic white": "nordic white", "white": "nordic white",
}
WAKE_SOUNDS = ("forest birds", "summer birds", "morning alps", "yoga harmony",
               "nepal bowls", "summer lake", "ocean waves")
LEVEL_MAX = 25
DURATION_MIN, DURATION_MAX = 4, 40


class SomneoUnreachable(ProviderError):
    """The device did not answer the local API (probe failed)."""


class SomneoError(ProviderError):
    """The local API answered, but not with the expected resource."""


def ready() -> Readiness:
    return Readiness(
        "somneo", True,
        "local HTTPS JSON API — the probe decides per model (HF3670/72 class verified)",
        "")


def _ssl_context() -> ssl.SSLContext:
    """The Somneo certificate is self-signed: verify off *for this local link only*."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def request(
    host: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    full_path: str = "",
) -> Any:
    """One JSON call to the Somneo. Tests monkeypatch this function."""
    url = f"https://{host}{full_path}" if full_path else f"https://{host}{BASE_PATH}{path}"
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request_ = urllib.request.Request(url, data=body, method=method.upper(),
                                      headers=headers)
    try:
        with urllib.request.urlopen(request_, timeout=timeout,  # noqa: S310 - local device
                                    context=_ssl_context()) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise SomneoError(
            f"the Somneo returned HTTP {exc.code} for {path or full_path}",
            "the model or firmware may not expose this resource; try "
            "`navig home somneo <id> probe`") from exc
    except (urllib.error.URLError, OSError, socket.timeout, ssl.SSLError) as exc:
        raise SomneoUnreachable(
            f"could not reach the Somneo at https://{host}: {str(exc)[:160]}",
            "check the IP, that the light is on the LAN, and that it is the Wi-Fi model "
            "(not a Bluetooth-only HF35xx)") from exc
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise SomneoError(
            f"the Somneo answered something that is not JSON for {path or full_path}",
            "this firmware may speak a different protocol") from exc
    if not isinstance(data, dict):
        raise SomneoError("the Somneo answered with a non-object payload")
    return data


def _raw_get(host: str, path: str, *, timeout: float = DEFAULT_TIMEOUT) -> str:
    """GET a non-JSON resource (the UPnP description XML) on the local link."""
    request_ = urllib.request.Request(f"https://{host}{path}", method="GET",
                                      headers={"Accept": "*/*"})
    try:
        with urllib.request.urlopen(request_, timeout=timeout,  # noqa: S310 - local device
                                    context=_ssl_context()) as response:
            return response.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, socket.timeout, ssl.SSLError) as exc:
        raise SomneoUnreachable(
            f"could not read {path} from the Somneo at {host}: {str(exc)[:160]}") from exc


def _host(device: Any) -> str:
    host = str(getattr(device, "address", "") or "").strip()
    if host.startswith(("https://", "http://")):
        host = host.split("://", 1)[1].rstrip("/")
    host = host.split("/", 1)[0]
    if not host:
        raise NotConfigured("the Somneo device has no address",
                            "add it with --address <somneo ip>")
    return host


def device_info(host: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict[str, str]:
    """Best-effort model/serial from ``/upnp/description.xml`` (unverified API)."""
    try:
        raw = _raw_get(host, DESCRIPTION_PATH, timeout=timeout)
    except ProviderError:
        return {}
    info: dict[str, str] = {}
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, TypeError):
        return info
    for element in root.iter():
        tag = str(element.tag).rsplit("}", 1)[-1].lower()
        text = (element.text or "").strip()
        if not text:
            continue
        if tag in ("friendlyname", "modelname", "modelnumber", "serialnumber",
                   "manufacturer", "modeldescription"):
            info[tag] = text
    return info


def probe(device: Any, *, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Decide whether this device exposes the local JSON API."""
    host = _host(device)
    try:
        status = request(host, "GET", "wusts", timeout=timeout)
    except ProviderError as exc:
        return {
            "supported": False,
            "verified": False,
            "host": host,
            "reason": str(exc),
            "hint": exc.hint or FALLBACK_HINT,
            "fallback": "smart plug / IR blaster / Somneo app automation",
        }
    info = device_info(host, timeout=timeout)
    model = next((info[key] for key in ("modelnumber", "modelname", "modeldescription")
                  if info.get(key)), "")
    normalized = model.upper()
    verified = any(normalized.startswith(prefix) for prefix in KNOWN_GOOD_MODELS)
    unverified = bool(normalized) and not verified
    return {
        "supported": True,
        "verified": verified,
        "unverified": unverified,
        "host": host,
        "model": model,
        "serial": info.get("serialnumber", ""),
        "info": info,
        "status": status,
        "hint": ("" if verified else
                 "this model is not in the verified HF3670/HF3672 class — the API "
                 "answered, but verify light/alarm behaviour before relying on it"),
    }


def _require(device: Any) -> dict[str, Any]:
    result = probe(device)
    if not result["supported"]:
        raise NotConfigured(
            f"the Somneo at {result['host']} does not answer the local JSON API",
            FALLBACK_HINT)
    return result


def normalize_state(light: dict[str, Any], status: dict[str, Any],
                    sensors: dict[str, Any]) -> dict[str, Any]:
    on = bool(light.get("onoff"))
    level = light.get("ltlvl")
    attributes: dict[str, Any] = {}
    if isinstance(level, (int, float)):
        attributes["brightness_pct"] = max(0, min(100, round(float(level) / LEVEL_MAX * 100)))
    if light.get("ngtlt"):
        attributes["night_light"] = True
    code = status.get("wusts")
    if code is not None:
        try:
            attributes["status"] = STATUS.get(int(code), f"code {code}")
        except (TypeError, ValueError):
            attributes["status"] = str(code)
    if status.get("dspon") is not None:
        attributes["display_always_on"] = bool(status["dspon"])
    if status.get("brght") is not None:
        attributes["display_brightness"] = int(status["brght"])
    for source, target in (("mstmp", "temperature"), ("msrhu", "humidity"),
                           ("mslux", "luminance"), ("mssnd", "noise")):
        if sensors.get(source) is not None:
            attributes[target] = sensors[source]
    return {"power": "on" if on else "off", "state": "on" if on else "off",
            "online": True, "attributes": attributes}


def _sensors(host: str) -> dict[str, Any]:
    return request(host, "GET", "wusrd")


def state(device: Any) -> dict[str, Any]:
    probe_result = _require(device)
    host = probe_result["host"]
    light = request(host, "GET", "wulgt")
    status = request(host, "GET", "wusts")
    try:
        sensors = _sensors(host)
    except ProviderError:
        sensors = {}
    normalized = normalize_state(light, status, sensors)
    normalized["attributes"]["model"] = probe_result.get("model", "")
    normalized["attributes"]["api_verified"] = probe_result.get("verified", False)
    return normalized


def _light_payload(light: dict[str, Any], *, on: bool | None = None,
                   level: int | None = None, night: bool | None = None) -> dict[str, Any]:
    payload = dict(light or {})
    payload.pop("wucrv", None)
    if on is not None:
        payload["onoff"] = bool(on)
    if night is not None:
        payload["ngtlt"] = bool(night)
        if night:
            payload["onoff"] = False
    if level is not None:
        payload["ltlvl"] = max(0, min(LEVEL_MAX, int(level)))
        if level > 0:
            payload["onoff"] = True
            payload["ngtlt"] = False
    return payload


def power(device: Any, on: bool) -> dict[str, Any]:
    probe_result = _require(device)
    host = probe_result["host"]
    light = request(host, "GET", "wulgt")
    request(host, "PUT", "wulgt", _light_payload(light, on=on, night=False))
    return {"provider": "somneo", "address": host, "power": "on" if on else "off"}


def toggle(device: Any) -> dict[str, Any]:
    current = state(device)["power"]
    return power(device, current != "on")


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    unsupported = sorted(set(command) - {"power", "brightness"})
    if unsupported:
        raise ProviderError(
            f"the Somneo provider cannot set: {', '.join(unsupported)}",
            "the wake light controls power and brightness; use "
            "`navig home somneo <id> sunrise|alarm` for curves and alarms")
    probe_result = _require(device)
    host = probe_result["host"]
    light = request(host, "GET", "wulgt")
    if "power" in command and not command["power"]:
        payload = _light_payload(light, on=False, night=False)
        request(host, "PUT", "wulgt", payload)
        return {"provider": "somneo", "address": host, "sent": {"power": "off"}}
    percent = command.get("brightness", 100)
    try:
        percent = int(round(float(percent)))
    except (TypeError, ValueError) as exc:
        raise ProviderError(f"brightness must be 0–100, got {percent!r}") from exc
    if not 0 <= percent <= 100:
        raise ProviderError(f"brightness must be 0–100, got {percent}")
    level = round(percent / 100 * LEVEL_MAX)
    payload = _light_payload(light, on=percent > 0, level=level, night=False)
    request(host, "PUT", "wulgt", payload)
    return {"provider": "somneo", "address": host,
            "sent": {"brightness_pct": percent, "level": level}}


def night_light(device: Any, on: bool) -> dict[str, Any]:
    probe_result = _require(device)
    host = probe_result["host"]
    light = request(host, "GET", "wulgt")
    request(host, "PUT", "wulgt", _light_payload(light, night=bool(on)))
    return {"provider": "somneo", "address": host, "night_light": bool(on)}


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    raise ProviderError("a wake-up light is not a vacuum",
                        "point the command at the vacuum's device id")


# -- themes / alarms ------------------------------------------------------


def _theme_index(host: str, path: str, name: str) -> int:
    """Find the integer index the device uses for a named theme."""
    data = request(host, "GET", path)
    values = list((data or {}).values())
    for index, item in enumerate(values):
        if isinstance(item, dict) and str(item.get("name", "")).strip().lower() == name:
            return index
    available = [str(item.get("name", "")).strip().lower()
                 for item in values if isinstance(item, dict) and item.get("name")]
    raise ProviderError(
        f"the Somneo does not offer the theme {name!r}",
        f"available: {', '.join(available) or 'none reported'}")


def parse_time(value: str) -> datetime.time:
    text = str(value or "").strip()
    for pattern in ("%H:%M", "%H:%M:%S", "%Hh%M"):
        try:
            return datetime.datetime.strptime(text, pattern).time()
        except ValueError:
            continue
    raise ProviderError(f"could not read the alarm time {value!r}", "use HH:MM, e.g. 07:00")


def days_to_int(value: Any) -> int:
    if isinstance(value, str):
        text = value.strip().lower()
        if text in DAY_GROUPS:
            return DAY_GROUPS[text]
        if not text:
            return DAY_GROUPS["daily"]
        parts = [part.strip() for part in text.replace(";", ",").split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        parts = [str(part).strip().lower() for part in value if str(part).strip()]
        if not parts:
            return DAY_GROUPS["daily"]
    else:
        return DAY_GROUPS["daily"]
    unknown = [part for part in parts if part not in WEEKDAYS]
    if unknown:
        raise ProviderError(f"unknown weekday(s): {', '.join(unknown)}",
                            f"use {', '.join(WEEKDAYS)}, or workdays/weekend/daily")
    return sum(DAY_BITS[day] for day in parts)


def days_list(value: int) -> list[str]:
    if value == 0:
        return ["tomorrow"]
    return [day for day in WEEKDAYS if value & DAY_BITS[day]]


def alarm(
    device: Any,
    *,
    at: str,
    days: Any = "daily",
    alarm: str = "",
    level: int = 20,
    minutes: int = 30,
    curve: str = "sunny day",
    sound: str = "off",
    channel: str = "",
    volume: int = 12,
) -> dict[str, Any]:
    """Program one alarm: time, days, sunrise curve and optional sound."""
    slot = str(alarm or getattr(device, "alarm", "") or "alarm0").strip().lower()
    if not slot.startswith("alarm") or not slot[5:].isdigit():
        raise ProviderError(f"invalid alarm slot {slot!r}", "e.g. alarm0")
    position = int(slot[5:]) + 1  # the device's prfnr is 1-based
    time_value = parse_time(at)
    days_value = days_to_int(days)
    if not 0 <= int(level) <= LEVEL_MAX:
        raise ProviderError(f"alarm level must be 0–{LEVEL_MAX}, got {level}")
    if not DURATION_MIN <= int(minutes) <= DURATION_MAX:
        raise ProviderError(
            f"sunrise duration must be {DURATION_MIN}–{DURATION_MAX} minutes, got {minutes}")
    curve_name = CURVES.get(str(curve or "").strip().lower())
    if curve_name is None:
        raise ProviderError(f"unknown light curve {curve!r}",
                            f"one of: {', '.join(sorted(set(CURVES.values())))}")
    source = str(sound or "off").strip().lower()
    if source in ("none", "no", "mute", "false"):
        source = "off"
    if source not in ("off", "wake-up", "radio"):
        raise ProviderError(f"unknown alarm sound {sound!r}", "off|wake-up|radio")
    if source == "wake-up":
        channel = str(channel or "forest birds").strip().lower()
        if channel not in WAKE_SOUNDS:
            raise ProviderError(f"unknown wake sound {channel!r}",
                                f"one of: {', '.join(WAKE_SOUNDS)}")
    elif source == "radio":
        channel = str(channel or "1").strip()
        if channel not in {"1", "2", "3", "4", "5"}:
            raise ProviderError("radio channel must be 1–5", "e.g. --channel 2")
    else:
        channel = ""

    probe_result = _require(device)
    host = probe_result["host"]
    # 1. time + days
    request(host, "PUT", "wualm/prfwu", {
        "prfnr": position, "almhr": time_value.hour, "almmn": time_value.minute,
        "daynm": days_value, "prfvs": True,
    })
    # 2. sunrise curve
    curve_index = _theme_index(host, "files/lightthemes", curve_name)
    request(host, "PUT", "wualm/prfwu", {
        "prfnr": position, "ctype": curve_index, "curve": int(level),
        "durat": int(minutes),
    })
    # 3. sound
    if source == "off":
        sound_payload = {"prfnr": position, "snddv": "off"}
    elif source == "radio":
        sound_payload = {"prfnr": position, "snddv": "fmr", "sndch": channel,
                         "sndlv": int(volume)}
    else:
        sound_index = _theme_index(host, "files/wakeup", channel)
        sound_payload = {"prfnr": position, "snddv": "wus",
                         "sndch": sound_index + 1, "sndlv": int(volume)}
    request(host, "PUT", "wualm/prfwu", sound_payload)
    # 4. enable
    request(host, "PUT", "wualm/prfwu",
            {"prfnr": position, "prfvs": True, "prfen": True})
    return {
        "provider": "somneo", "slot": slot, "position": position,
        "time": time_value.strftime("%H:%M"), "days": days_list(days_value),
        "curve": curve_name, "level": int(level), "minutes": int(minutes),
        "sound": source, "channel": channel,
        "api_verified": probe_result.get("verified", False),
    }


def alarm_list(device: Any) -> dict[str, Any]:
    probe_result = _require(device)
    host = probe_result["host"]
    enabled = request(host, "GET", "wualm/aenvs")
    times = request(host, "GET", "wualm/aalms")
    rows: list[dict[str, Any]] = []
    prfen = enabled.get("prfen") or []
    prfvs = enabled.get("prfvs") or []
    almhr = times.get("almhr") or []
    almmn = times.get("almmn") or []
    daynm = times.get("daynm") or []
    for index in range(len(prfen)):
        rows.append({
            "slot": f"alarm{index}",
            "enabled": bool(prfen[index]),
            "visible": bool(prfvs[index]) if index < len(prfvs) else True,
            "time": f"{int(almhr[index]):02d}:{int(almmn[index]):02d}"
                    if index < len(almhr) and index < len(almmn) else "—",
            "days": days_list(int(daynm[index])) if index < len(daynm) else [],
        })
    return {"provider": "somneo", "alarms": rows, "api_verified":
            probe_result.get("verified", False)}


def dismiss_alarm(device: Any) -> dict[str, Any]:
    probe_result = _require(device)
    request(probe_result["host"], "PUT", "wualm/alctr", {"disms": True})
    return {"provider": "somneo", "dismissed": True}


def snooze_alarm(device: Any) -> dict[str, Any]:
    probe_result = _require(device)
    request(probe_result["host"], "PUT", "wualm/alctr", {"tapsz": True})
    return {"provider": "somneo", "snoozed": True}


def set_display(device: Any, *, always_on: bool | None = None,
                brightness: int | None = None) -> dict[str, Any]:
    probe_result = _require(device)
    host = probe_result["host"]
    status = request(host, "GET", "wusts")
    payload: dict[str, Any] = {}
    if always_on is not None:
        payload["dspon"] = bool(always_on)
    if brightness is not None:
        payload["brght"] = max(1, min(6, int(brightness)))
    if not payload:
        raise ProviderError("nothing to set", "use --brightness 1–6 or --always-on/--no")
    request(host, "PUT", "wusts", payload)
    return {"provider": "somneo", "display": payload,
            "previous": {"dspon": status.get("dspon"), "brght": status.get("brght")}}


def sunset(
    device: Any,
    *,
    minutes: int = 30,
    level: int = 20,
    curve: str = "sunny day",
    sound: str = "off",
    volume: int = 8,
) -> dict[str, Any]:
    curve_name = CURVES.get(str(curve or "").strip().lower())
    if curve_name is None:
        raise ProviderError(f"unknown light curve {curve!r}",
                            f"one of: {', '.join(sorted(set(CURVES.values())))}")
    if not DURATION_MIN <= int(minutes) <= DURATION_MAX:
        raise ProviderError(
            f"sunset duration must be {DURATION_MIN}–{DURATION_MAX} minutes, got {minutes}")
    if not 0 <= int(level) <= LEVEL_MAX:
        raise ProviderError(f"sunset level must be 0–{LEVEL_MAX}, got {level}")
    probe_result = _require(device)
    host = probe_result["host"]
    existing = request(host, "GET", "wudsk")
    curve_index = _theme_index(host, "files/dusklightthemes", curve_name)
    source = str(sound or "off").strip().lower()
    payload = dict(existing)
    payload.update({"onoff": True, "durat": int(minutes), "ctype": curve_index,
                    "curve": int(level)})
    if source in ("off", "none", ""):
        payload["snddv"] = "off"
    elif source.startswith("radio"):
        payload["snddv"] = "fmr"
        payload["sndch"] = channel_or_default_radio(source)
    else:
        payload["snddv"] = "dus"
        payload["sndch"] = str(_theme_index(host, "files/winddowndusk", source) + 1)
    payload["sndlv"] = int(volume)
    request(host, "PUT", "wudsk", payload)
    return {"provider": "somneo", "sunset": True, "minutes": int(minutes),
            "curve": curve_name, "level": int(level)}


def channel_or_default_radio(sound: str) -> str:
    """``radio`` means FM preset 1; an explicit ``radio 2`` selects preset 2."""
    parts = str(sound).split()
    if len(parts) == 2 and parts[1].isdigit():
        return parts[1]
    return "1"


def sunrise(
    device: Any,
    *,
    minutes: int = 20,
    from_pct: int = 1,
    to_pct: int = 100,
    steps: int = 12,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """A software sunrise now: ramp the lamp from ``from_pct`` to ``to_pct``."""
    minutes = max(1, min(60, int(minutes)))
    steps = max(2, min(120, int(steps)))
    from_pct = max(0, min(100, int(from_pct)))
    to_pct = max(from_pct, min(100, int(to_pct)))
    probe_result = _require(device)
    host = probe_result["host"]
    light = request(host, "GET", "wulgt")
    interval = (minutes * 60) / steps
    levels: list[int] = []
    for index in range(steps):
        fraction = index / (steps - 1)
        percent = round(from_pct + (to_pct - from_pct) * fraction)
        percent = max(1, percent) if to_pct > 0 else 0
        levels.append(percent)
        level = round(percent / 100 * LEVEL_MAX)
        payload = _light_payload(light, on=percent > 0, level=level, night=False)
        request(host, "PUT", "wulgt", payload)
        if index < steps - 1:
            sleep(interval)
    return {"provider": "somneo", "sunrise": True, "minutes": minutes,
            "steps": steps, "levels": levels,
            "api_verified": probe_result.get("verified", False)}
