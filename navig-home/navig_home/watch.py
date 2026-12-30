"""The watch loop — poll state, notice meaningful transitions, say something.

``navig home watch`` is opt-in and interruptible. The first tick is the baseline (silence);
after that, only changes worth interrupting a human for become lines: a vacuum that starts,
docks or errors, a climate mode change, a temperature or humidity swing, a device that stops
answering.

Two halves, deliberately separate and testable without a network:

* :func:`transitions` — pure diff of two snapshots, no I/O;
* :func:`announce` — render the persona line and hand it to the speech layer.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from navig_home import control, persona as persona_mod, speech
from navig_home.inventory import Device

#: Kinds the watch loop polls. Anything else has no meaningful "changed" signal here.
WATCH_KINDS = ("light", "switch", "vacuum", "climate", "humidifier", "media",
               "washer", "dryer", "dishwasher")

#: LG throttles status calls (300 s floor, 24 h ban below): the generic watch loop polls
#: lights every few seconds, so LG rows are cached and refreshed at most once per window.
LG_KINDS = ("washer", "dryer", "dishwasher")
LG_POLL_SECONDS = 300.0
_LG_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def reset_lg_cache() -> None:
    """Forget cached LG rows (tests, or after a manual status read)."""
    _LG_CACHE.clear()

#: How loud a transition is when several happen to the same device in one tick.
PRIORITY: dict[str, int] = {
    "vacuum_error": 100,
    "washer_error": 100,
    "dryer_error": 100,
    "dishwasher_error": 100,
    "device_offline": 90,
    "device_online": 80,
    "washer_finished": 75,
    "dryer_finished": 75,
    "dishwasher_finished": 75,
    "vacuum_started": 70,
    "washer_started": 60,
    "dryer_started": 60,
    "dishwasher_started": 60,
    "vacuum_paused": 60,
    "washer_paused": 40,
    "dryer_paused": 40,
    "dishwasher_paused": 40,
    "vacuum_docked": 50,
    "vacuum_battery_low": 40,
    "climate_mode": 35,
    "light_on": 30,
    "light_off": 30,
    "switch_on": 30,
    "switch_off": 30,
    "media_on": 30,
    "media_off": 30,
    "climate_on": 30,
    "climate_off": 30,
    "humidifier_on": 30,
    "humidifier_off": 30,
    "climate_target": 20,
    "temperature_changed": 15,
    "humidity_changed": 10,
}


@dataclass
class Transition:
    device_id: str
    name: str
    room: str
    kind: str
    event: str
    previous: Any = None
    current: Any = None
    value: Any = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "device": self.device_id,
            "name": self.name,
            "room": self.room,
            "kind": self.kind,
            "event": self.event,
            "previous": self.previous,
            "current": self.current,
            "value": self.value,
        }

    def label(self) -> str:
        value = "" if self.value is None else f" → {self.value}"
        return f"{self.name}: {self.event.replace('_', ' ')}{value}"


@dataclass
class Announcement:
    line: str
    transition: Transition
    delivered: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "line": self.line,
            "event": self.transition.event,
            "device": self.transition.device_id,
            "room": self.transition.room,
            "delivered": self.delivered,
            "error": self.error,
        }


def watchable(devices: list[Device]) -> list[Device]:
    return [device for device in devices if device.kind in WATCH_KINDS]


def snapshot(devices: list[Device]) -> dict[str, dict[str, Any]]:
    """One poll of every watchable device; a provider failure is data, not a crash.

    LG appliances are read at most once per :data:`LG_POLL_SECONDS` even when the loop
    ticks faster: LG bans accounts that poll its status API more often than that.
    """
    rows: dict[str, dict[str, Any]] = {}
    now = time.monotonic()
    for device in watchable(devices):
        if device.kind in LG_KINDS:
            cached = _LG_CACHE.get(device.id)
            if cached is not None and now - cached[0] < LG_POLL_SECONDS:
                rows[device.id] = cached[1]
                continue
        row = control.snapshot(device)
        rows[device.id] = row
        if device.kind in LG_KINDS:
            _LG_CACHE[device.id] = (now, row)
    return rows


def _state_value(snapshot_row: dict[str, Any], key: str, default: Any = None) -> Any:
    state = snapshot_row.get("state") or {}
    attributes = state.get("attributes") or {}
    if key in attributes:
        return attributes[key]
    return state.get(key, default)


def _vehicle_event(state_text: str) -> str:
    text = str(state_text or "").lower()
    if any(word in text for word in ("error", "stuck", "fault", "blocked")):
        return "vacuum_error"
    if any(word in text for word in ("clean", "sweep", "start", "spot")):
        return "vacuum_started"
    if any(word in text for word in ("pause", "hold")):
        return "vacuum_paused"
    if any(word in text for word in ("dock", "charg", "home", "return")):
        return "vacuum_docked"
    return ""


def _appliance_event(before: str, now: str, error: str = "", kind: str = "") -> str:
    """LG washer/dryer/dishwasher state changes worth a sentence."""
    before = str(before or "").lower()
    now = str(now or "").lower()
    prefix = kind if kind in ("washer", "dryer", "dishwasher") else "washer"
    if now == "error" and error:
        return f"{prefix}_error"
    if now == "finished" and before in ("running", "paused", "scheduled"):
        return f"{prefix}_finished"
    if now == "running" and before in ("paused", "standby", "off", "scheduled", "unknown", ""):
        return f"{prefix}_started"
    if now == "paused" and before == "running":
        return f"{prefix}_paused"
    return ""


def _delta(previous: Any, current: Any) -> float | None:
    try:
        return abs(float(current) - float(previous))
    except (TypeError, ValueError):
        return None


def transitions(previous: dict[str, dict[str, Any]],
                current: dict[str, dict[str, Any]]) -> list[Transition]:
    """Diff two snapshots. Pure: no provider call, no clock, no randomness."""
    found: list[Transition] = []
    for device_id, row in current.items():
        before = previous.get(device_id)
        if before is None:
            continue  # a device that appeared mid-run has no baseline worth announcing
        name = str(row.get("name") or device_id)
        room = str(row.get("room") or "")
        kind = str(row.get("kind") or "other")

        was_ok = bool(before.get("ok"))
        is_ok = bool(row.get("ok"))
        if was_ok and not is_ok:
            found.append(Transition(device_id, name, room, kind, "device_offline",
                                    previous="reachable", current="unreachable"))
            continue
        if not was_ok and is_ok:
            found.append(Transition(device_id, name, room, kind, "device_online",
                                    previous="unreachable", current="reachable"))
            continue
        if not (was_ok and is_ok):
            continue

        if kind == "vacuum":
            before_event = _vehicle_event(str((before.get("state") or {}).get("state") or ""))
            now_event = _vehicle_event(str((row.get("state") or {}).get("state") or ""))
            if now_event and now_event != before_event:
                found.append(Transition(device_id, name, room, kind, now_event,
                                        previous=before_event or "unknown",
                                        current=now_event))
            battery_before = _state_value(before, "battery")
            battery_now = _state_value(row, "battery")
            low_before = isinstance(battery_before, (int, float)) and battery_before <= 20
            low_now = isinstance(battery_now, (int, float)) and battery_now <= 20
            if low_now and not low_before:
                found.append(Transition(device_id, name, room, kind, "vacuum_battery_low",
                                        previous=battery_before, current=battery_now,
                                        value=battery_now))
            continue

        if kind in ("washer", "dryer", "dishwasher"):
            before_state = str((before.get("state") or {}).get("state") or "")
            now_state = str((row.get("state") or {}).get("state") or "")
            error_now = str(((row.get("state") or {}).get("attributes") or {})
                            .get("error") or "")
            event = _appliance_event(before_state, now_state, error_now, kind)
            if event:
                found.append(Transition(device_id, name, room, kind, event,
                                        previous=before_state or "unknown",
                                        current=now_state or "unknown"))
            continue

        previous_power = str(before.get("power") or "unknown")
        current_power = str(row.get("power") or "unknown")
        if previous_power != current_power and current_power in ("on", "off") \
                and previous_power in ("on", "off"):
            found.append(Transition(device_id, name, room, kind, f"{kind}_{current_power}",
                                    previous=previous_power, current=current_power))

        if kind == "climate":
            mode_before = _state_value(before, "mode")
            mode_now = _state_value(row, "mode")
            if mode_now is not None and mode_before is not None and mode_now != mode_before:
                found.append(Transition(device_id, name, room, kind, "climate_mode",
                                        previous=mode_before, current=mode_now, value=mode_now))
            target_before = _state_value(before, "target_temp")
            target_now = _state_value(row, "target_temp")
            delta = _delta(target_before, target_now)
            if delta is not None and delta >= 0.1:
                found.append(Transition(device_id, name, room, kind, "climate_target",
                                        previous=target_before, current=target_now,
                                        value=target_now))
            current_before = _state_value(before, "current_temp")
            current_now = _state_value(row, "current_temp")
            delta = _delta(current_before, current_now)
            if delta is not None and delta >= 1.0:
                found.append(Transition(device_id, name, room, kind, "temperature_changed",
                                        previous=current_before, current=current_now,
                                        value=round(float(current_now), 1)))

        if kind == "humidifier":
            humidity_before = _state_value(before, "humidity")
            humidity_now = _state_value(row, "humidity")
            delta = _delta(humidity_before, humidity_now)
            if delta is not None and delta >= 3.0:
                found.append(Transition(device_id, name, room, kind, "humidity_changed",
                                        previous=humidity_before, current=humidity_now,
                                        value=humidity_now))
    return found


def meaningful(transitions_in: list[Transition]) -> list[Transition]:
    """Keep the loudest transition per device — one line per device per tick."""
    best: dict[str, Transition] = {}
    for transition in transitions_in:
        score = PRIORITY.get(transition.event, 0)
        current = best.get(transition.device_id)
        if current is None or score > PRIORITY.get(current.event, 0):
            best[transition.device_id] = transition
    return list(best.values())


def announce(transitions_in: list[Transition],
             *,
             devices: list[Device],
             persona: persona_mod.Persona | None = None,
             speaker: Callable[..., dict[str, Any]] | None = None,
             rng: random.Random | None = None,
             dry_run: bool = False) -> list[Announcement]:
    """Render and deliver one line per device; delivery failures are reported, not raised."""
    voice = persona or persona_mod.load()
    send = speaker or speech.speak
    announcements: list[Announcement] = []
    for transition in meaningful(transitions_in):
        line = persona_mod.line(
            voice, transition.event, rng=rng,
            name=transition.name, room=transition.room, value=transition.value,
            previous=transition.previous, state=transition.current,
        )
        if not line:
            continue
        announcement = Announcement(line=line, transition=transition)
        if dry_run:
            announcement.delivered = [{"channel": "dry-run", "target": transition.room or "all"}]
            announcements.append(announcement)
            continue
        try:
            result = send(line, devices=devices, room=transition.room)
            announcement.delivered = list(result.get("delivered") or [])
        except Exception as exc:  # noqa: BLE001 - one failed line must not stop the loop
            announcement.error = str(exc)
        announcements.append(announcement)
    return announcements


def render_snapshot(rows: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """A JSON-ready view of one poll, for ``watch --once --json``."""
    result: list[dict[str, Any]] = []
    for device_id, row in rows.items():
        result.append({
            "device": device_id,
            "name": row.get("name", ""),
            "room": row.get("room", ""),
            "kind": row.get("kind", ""),
            "provider": row.get("provider", ""),
            "reachable": bool(row.get("ok")),
            "ready": bool(row.get("ready")),
            "power": row.get("power", "unknown"),
            "state": (row.get("state") or {}).get("state", "unknown"),
            "attributes": (row.get("state") or {}).get("attributes", {}),
            "error": row.get("error", ""),
            "hint": row.get("hint", ""),
        })
    return result
