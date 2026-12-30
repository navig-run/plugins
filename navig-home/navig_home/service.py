"""The home as the Home app and the chat tools use it, so both do the same thing.

Everything here is blocking (it talks to devices); callers run it in a thread. A device that
does not answer is reported with its own error and never hides the others.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterable

from navig_home import accounts, control, finder, inventory, scenes, speech
from navig_home.errors import HomeError, NotFound, UsageError
from navig_home.inventory import Device

_log = logging.getLogger(__name__)

#: Machines that run a cycle with water and heat: starting one is asked first.
APPLIANCES = ("washer", "dryer", "dishwasher")
CYCLE = ("start", "pause", "stop")
#: Reached through a maker's cloud, which limits how often it may be asked.
_CLOUD = ("alexa", "lg", "vesync", "dreo")
CLOUD_SECONDS, LOCAL_SECONDS = 60.0, 5.0
#: After a command a device can report its old state for some seconds (Govee lights do).
SETTLE_SECONDS = 6.0
_CLOUD_PAUSE, _LOCAL_PAUSE = 2.0, 0.5

# ── telling open clients ─────────────────────────────────────────────────

_listeners: list[Callable[[dict[str, Any]], None]] = []


def add_listener(listener: Callable[[dict[str, Any]], None]) -> None:
    """Call ``listener({"kind": …})`` whenever the home changed through NAVIG."""
    _listeners.append(listener)


def changed(kind: str, **details: Any) -> None:
    for listener in list(_listeners):
        try:
            listener({"kind": kind, **details})
        except Exception as exc:  # noqa: BLE001 - a closed client must not undo a command
            _log.debug("navig-home: a listener failed: %s", exc)


# ── reading ──────────────────────────────────────────────────────────────

_seen: dict[str, tuple[float, dict[str, Any]]] = {}
_asking: dict[str, threading.Lock] = {}
#: What a device was just told, and until when an answer that says otherwise is asked again.
_told: dict[str, tuple[dict[str, Any], float]] = {}


def _tell(device: Device, done: dict[str, Any]) -> None:
    """Remember what a command should lead to. ``done`` is what ``control`` answered."""
    action, wanted = done.get("action"), dict(done.get("command") or {})
    if action in ("on", "off"):
        wanted["power"] = action == "on"
    elif action == "toggle":
        wanted["power"] = (done.get("result") or {}).get("power")
    wanted = {key: value for key, value in wanted.items()
              if key in ("power", "brightness") and value is not None}
    _told[device.id] = (wanted, time.monotonic() + SETTLE_SECONDS)
    _seen.pop(device.id, None)


def _arrived(wanted: dict[str, Any], read: dict[str, Any]) -> bool:
    """Whether a reading shows the command. What a device does not report counts as arrived."""
    power = read.get("power")
    if "power" in wanted and power in ("on", "off") and (power == "on") != bool(wanted["power"]):
        return False
    level = ((read.get("state") or {}).get("attributes") or {}).get("brightness_pct")
    if wanted.get("brightness") and isinstance(level, (int, float)):
        return abs(level - float(wanted["brightness"])) <= 2
    return True


def _read(device: Device) -> dict[str, Any]:
    """Ask a device, and after a command ask again until the answer shows it."""
    while True:
        told = _told.get(device.id)
        read = control.snapshot(device)
        if told is None:
            return read
        if not read["ok"] or _arrived(told[0], read) or time.monotonic() >= told[1]:
            if _told.get(device.id) is told:  # else a newer command came in meanwhile
                del _told[device.id]
                return read
            continue
        time.sleep(_CLOUD_PAUSE if device.provider in _CLOUD else _LOCAL_PAUSE)


def describe(device: Device) -> dict[str, Any]:
    """What a client needs to show a device: no address, no account id, no credential name."""
    return {"id": device.id, "name": device.name, "room": device.room, "kind": device.kind,
            "provider": device.provider, "capabilities": list(device.capabilities),
            "asks_first": device.kind in APPLIANCES}


def state(device: Device) -> dict[str, Any]:
    """How a device is now. The answer is kept for a moment, so several open windows do not
    each ask the maker's cloud. Right after a command this waits until the device shows it."""
    keep = CLOUD_SECONDS if device.provider in _CLOUD else LOCAL_SECONDS
    with _asking.setdefault(device.id, threading.Lock()):
        at, known = _seen.get(device.id, (0.0, {}))
        if known and device.id not in _told and time.monotonic() - at < keep:
            return known
        read = _read(device)
        now = read.get("state") or {}
        answer = {"id": device.id, "ok": read["ok"], "online": read.get("online"),
                  "power": read.get("power", "unknown"), "state": now.get("state", "unknown"),
                  "attributes": now.get("attributes") or {},
                  "error": read.get("error", ""), "hint": read.get("hint", "")}
        _seen[device.id] = (time.monotonic(), answer)
        return answer


def states(devices: list[Device]) -> list[dict[str, Any]]:
    if not devices:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(devices))) as pool:
        return list(pool.map(state, devices))


def home() -> dict[str, Any]:
    """The devices and what the finder saw. Asks no device, so it answers at once."""
    waiting, others = [], []
    found = finder.load()
    for item in found.values():
        if item.state == finder.READY:
            continue
        row = {"key": item.key, "title": item.title(), "label": item.label, "kind": item.kind,
               "address": item.ip, "vendor": item.vendor, "needs": item.needs,
               "can_control": item.state != finder.NO_CONNECTOR,
               "brand": {"lefant": "tuya"}.get(item.provider, item.provider)}
        (others if item.state == finder.UNKNOWN else waiting).append(row)
    return {"devices": [describe(device) for device in inventory.load()],
            "waiting": waiting, "others": others,
            "looking": _looking.locked() or finder.looking(), "auto": finder.enabled(),
            "last_look": max((item.last_seen for item in found.values()), default=0)}


# ── acting ───────────────────────────────────────────────────────────────


def starts_cycle(device: Device, do: str) -> bool:
    return device.kind in APPLIANCES and do in ("on", "toggle", "start")


def _do(device: Device, do: str, values: dict[str, Any]) -> dict[str, Any]:
    if do == "set":
        pairs = [f"{key}={scenes._value_text(value)}" for key, value in values.items()]
        command = control.parse_assignments(pairs)
        if (command.get("brightness") or "color" in command or "color_temp" in command) \
                and "power" in device.capabilities:
            command.setdefault("power", True)  # "the lamp at 20%" means it is on
        return control.settings(device, command)
    if do in ("on", "off"):
        return control.power(device, do == "on")
    if do == "toggle":
        return control.toggle(device)
    if device.kind == "vacuum":
        return control.vacuum(device, do)
    if device.kind in APPLIANCES and do in CYCLE:
        from navig_home.providers import lg  # noqa: PLC0415 - the only maker of these so far

        if device.provider != "lg":
            raise UsageError(f"{device.name} cannot be started or stopped from here")
        return lg.control(device, do)
    if do in control.MEDIA_ACTIONS:
        return control.settings(device, {"media": do})
    raise UsageError(f"{device.name} cannot do {do!r}")


def act(device: Device, do: str, values: dict[str, Any] | None = None, *,
        asked: bool = False) -> None:
    """Do one thing with one device. ``asked`` says the owner confirmed an appliance."""
    if starts_cycle(device, do) and not asked:
        raise UsageError(f"starting {device.name} needs a yes from the owner first")
    _tell(device, _do(device, do, values or {}))
    changed("device", id=device.id)


def act_all(devices: Iterable[Device], do: str,
            values: dict[str, Any] | None = None) -> dict[str, list[dict[str, Any]]]:
    """The same thing for several devices. Makers are asked side by side, the devices of one
    maker one after the other, because they share one session."""
    groups: dict[str, list[Device]] = {}
    for device in devices:
        groups.setdefault(device.provider, []).append(device)

    def run(group: list[Device]) -> list[dict[str, Any]]:
        rows = []
        for device in group:
            row = {"id": device.id, "name": device.name}
            try:
                act(device, do, values)
            except HomeError as exc:
                row.update(error=str(exc), hint=exc.hint)
            rows.append(row)
        return rows

    if not groups:
        return {"done": [], "failed": []}
    with ThreadPoolExecutor(max_workers=len(groups)) as pool:
        rows = [row for part in pool.map(run, groups.values()) for row in part]
    return {"done": [row for row in rows if "error" not in row],
            "failed": [row for row in rows if "error" in row]}


def pick(*, device: str = "", room: str = "", kind: str = "") -> list[Device]:
    """The devices meant by a name, a room, a kind, or a room and a kind."""
    everything = inventory.load()
    if device:
        return [inventory.resolve(device, everything)]
    if not room and not kind:
        raise UsageError("say which device, room or kind")
    chosen = [d for d in everything
              if (not kind or d.kind == kind)
              and (not room or d.room.strip().lower() == room.strip().lower())]
    if not kind:  # "the kitchen off" is not about a wash that is running
        chosen = [d for d in chosen if d.kind not in APPLIANCES]
    if not chosen:
        rooms = sorted({d.room for d in everything if d.room})
        raise NotFound("no device there", f"rooms: {', '.join(rooms) or 'none named yet'}")
    return chosen


# ── scenes and speech ────────────────────────────────────────────────────


def scene_list() -> list[dict[str, Any]]:
    """Every scene with its steps in the form the scene editor saves."""
    return [{**scene.as_dict(), "steps": [_step_row(step) for step in scene.steps]}
            for scene in scenes.available(inventory.load())]


def _step_row(step: scenes.Step) -> dict[str, Any]:
    value = step.value
    if step.action == "power":
        value = "on" if value else "off"
    row = {step.action: value}
    if step.device:
        row["device"] = step.device
    if step.room:
        row["room"] = step.room
    return row


def run_scene(name: str, *, asked: bool = False) -> dict[str, Any]:
    """Run a scene to its end: a lamp without power must not keep the vacuum from starting."""
    devices = inventory.load()
    known = scenes.available(devices)

    def execute(device: Device, step: scenes.Step) -> dict[str, Any]:
        do = {"power": "on" if step.value else "off"}.get(step.action, step.action)
        if starts_cycle(device, do) and not asked:
            raise UsageError(f"starting {device.name} needs a yes from the owner first")
        done = scenes.default_executor(device, step)
        _tell(device, done)
        return done

    def say(*, text: str, room: str) -> dict[str, Any]:
        return speech.speak(text, devices=devices, room=room)

    result = scenes.run_scene(scenes.find(known, name), devices, scenes=known,
                              executor=execute, speaker=say, keep_going=True)
    changed("scene", name=result.scene)
    names = {device.id: device.name for device in devices}
    return {**result.as_dict(), "results": [
        {**step.as_dict(), "name": names.get(step.target, step.target)}
        for step in result.steps]}


def speak(text: str, *, room: str = "", device: str = "") -> dict[str, Any]:
    return speech.speak(text, devices=inventory.load(), room=room, device_id=device)


# ── looking for devices ──────────────────────────────────────────────────

_looking = threading.Lock()


def look() -> bool:
    """Start one pass of the finder. False when one is already running."""
    if finder.looking() or not _looking.acquire(blocking=False):
        return False

    def run() -> None:
        try:
            finder.run()
        except (HomeError, OSError) as exc:
            _log.warning("navig-home: looking for devices failed: %s", exc)
        finally:
            _looking.release()
            changed("found")

    threading.Thread(target=run, name="navig-home-look", daemon=True).start()
    return True


# ── accounts ─────────────────────────────────────────────────────────────


def connect(brand: str, values: dict[str, str]) -> dict[str, Any]:
    result = accounts.connect(brand, values)
    changed("connected", brand=result.brand)
    return {"brand": result.brand, "added": [describe(device) for device in result.added],
            "updated": len(result.updated), "away": result.away, "others": result.others}


#: The one Amazon sign-in that can be open: ``state`` is "", "waiting", "done" or "failed".
_amazon: dict[str, str] = {"state": "", "link": "", "error": ""}
_amazon_busy = threading.Lock()


def amazon() -> dict[str, str]:
    return dict(_amazon)


def amazon_sign_in(email: str, domain: str, *, wait: float = 20.0) -> dict[str, str]:
    """Open Amazon's own page on this machine and return its link. The rest happens in the
    background: when the owner has signed in, the speakers are added."""
    from navig_home.providers import alexa  # noqa: PLC0415 - needs the optional library

    if not _amazon_busy.acquire(blocking=False):
        return amazon()
    try:
        page = alexa._home()
    except HomeError:
        _amazon_busy.release()
        raise
    _amazon.update(state="opening", link="", error="")
    opened = threading.Event()

    def link(url: str) -> None:
        _amazon.update(state="waiting", link=url)
        opened.set()

    def run() -> None:
        try:
            asyncio.run(page.sign_in(email, domain, note=link))
            connect("alexa", {})
            _amazon.update(state="done", link="")
        except Exception as exc:  # noqa: BLE001 - reported to the waiting window
            _amazon.update(state="failed", link="", error=str(exc))
        finally:
            _amazon_busy.release()
            opened.set()
            changed("connected", brand="alexa")

    threading.Thread(target=run, name="navig-home-amazon", daemon=True).start()
    opened.wait(wait)
    return amazon()
