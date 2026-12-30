"""Chat tools for the home: look, act, run a scene, speak.

Lights, TV, music, the vacuum and scenes act at once. Starting a washer, dryer or dishwasher
is a tool of its own that NAVIG asks about first.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

try:
    from navig.tools.registry import BaseTool, ToolResult
except ImportError as exc:  # agent tools are part of navig's agent - only navig loads this
    raise ImportError("navig_home.agent_tools needs navig (pip install navig)") from exc

from navig_home import inventory, scenes, service
from navig_home.errors import HomeError

_log = logging.getLogger(__name__)

_KINDS = "light, switch, media (TV and speakers), vacuum, purifier, humidifier, climate"
_DO = ("on", "off", "toggle", "start", "pause", "stop", "dock", "locate",
       "play", "next", "previous", "mute")
#: Tool argument → the setting it changes.
_SETTINGS = {"brightness": "brightness", "color": "color", "color_temp": "color_temp",
             "temperature": "target_temp", "mode": "mode", "fan": "fan", "humidity": "humidity",
             "app": "app"}


def _text(args: dict[str, Any], name: str) -> str:
    return str(args.get(name) or "").strip()


class _HomeTool(BaseTool):
    owner_only = True  # what is on at home says whether anyone is there

    def work(self, args: dict[str, Any]) -> Any:
        raise NotImplementedError

    async def run(self, args, on_status=None) -> ToolResult:
        try:
            output = await asyncio.to_thread(self.work, args or {})
        except HomeError as exc:
            return ToolResult(self.name, False, error=f"{exc}. {exc.hint}" if exc.hint else str(exc))
        except Exception as exc:  # noqa: BLE001 - a tool must never raise
            _log.warning("%s failed: %s", self.name, exc)
            return ToolResult(self.name, False, error=str(exc))
        return ToolResult(self.name, True, output=output)


class HomeStatusTool(_HomeTool):
    name = "home_status"
    description = (
        "The devices at the owner's home (lights, TV, speakers, vacuum, washer, air purifier) "
        "with their live state, and the names of the scenes. Read-only."
    )
    parameters = [
        {"name": "device", "type": "string", "required": False,
         "description": "One device by name. Omit for the whole home."},
    ]

    def work(self, args: dict[str, Any]) -> Any:
        everything = inventory.load()
        wanted = _text(args, "device")
        devices = [inventory.resolve(wanted, everything)] if wanted else everything
        rows = []
        for device, now in zip(devices, service.states(devices)):
            row = {"name": device.name, "room": device.room, "kind": device.kind}
            if now["ok"]:
                row.update(state=now["state"], power=now["power"], details=now["attributes"])
            else:
                row.update(not_answering=now["error"], hint=now["hint"])
            rows.append(row)
        out: dict[str, Any] = {"devices": rows}
        if not wanted:
            out["scenes"] = [scene.label or scene.name for scene in scenes.available(everything)]
        return out


class HomeControlTool(_HomeTool):
    name = "home_control"
    description = (
        "Control devices at home now: switch lights and the TV, dim or colour a light, start "
        "or dock the vacuum, play music, open an app on the TV. Name one device, or a kind "
        "and/or a room to act on all of them (kind=light with do=off: every light off). The "
        "result lists what was done and what failed; tell the owner about both."
    )
    parameters = [
        {"name": "device", "type": "string", "required": False,
         "description": "One device by name."},
        {"name": "kind", "type": "string", "required": False,
         "description": f"All devices of this kind: {_KINDS}."},
        {"name": "room", "type": "string", "required": False,
         "description": "Only the devices in this room."},
        {"name": "do", "type": "string", "required": False,
         "description": f"One of: {', '.join(_DO)}. The vacuum takes start, pause, dock, "
                        "locate. Omit it when only changing settings."},
        {"name": "brightness", "type": "integer", "required": False, "description": "0 to 100."},
        {"name": "color", "type": "string", "required": False, "description": "#rrggbb"},
        {"name": "color_temp", "type": "integer", "required": False,
         "description": "White in kelvin: 2700 is warm, 6500 is cold."},
        {"name": "volume", "type": "integer", "required": False, "description": "0 to 100."},
        {"name": "app", "type": "string", "required": False,
         "description": "Open this app on the TV, for example netflix."},
        {"name": "temperature", "type": "number", "required": False, "description": "Celsius."},
        {"name": "mode", "type": "string", "required": False,
         "description": "The device's own mode name, for example sleep or auto."},
        {"name": "fan", "type": "string", "required": False, "description": "Fan level."},
        {"name": "humidity", "type": "integer", "required": False,
         "description": "Target humidity, 0 to 100."},
    ]

    def work(self, args: dict[str, Any]) -> Any:
        do = _text(args, "do").lower()
        if do and do not in _DO:
            raise HomeError(f"unknown action {do!r}", f"one of: {', '.join(_DO)}")
        values = {setting: args[name] for name, setting in _SETTINGS.items()
                  if args.get(name) not in (None, "")}
        if args.get("volume") not in (None, ""):
            values["volume"] = round(max(0.0, min(100.0, float(args["volume"]))) / 100, 2)
        if not do and not values:
            raise HomeError("nothing to do", "pass `do` or a setting such as brightness")
        devices = service.pick(device=_text(args, "device"), room=_text(args, "room"),
                               kind=_text(args, "kind").lower())
        held = [device.name for device in devices if service.starts_cycle(device, do)]
        if held:
            raise HomeError(f"{', '.join(held)}: use home_appliance, which asks the owner first")
        out = service.act_all(devices, do) if do else {"done": [], "failed": []}
        if values:
            refused = {row["id"] for row in out["failed"]}
            after = service.act_all([d for d in devices if d.id not in refused], "set", values)
            out = {"done": after["done"], "failed": out["failed"] + after["failed"]}
        if not out["done"]:
            first = out["failed"][0]
            raise HomeError(f"{first['name']}: {first['error']}", first["hint"])
        return {"done": [row["name"] for row in out["done"]],
                "failed": [{k: row[k] for k in ("name", "error", "hint")}
                           for row in out["failed"]]}


class HomeSceneTool(_HomeTool):
    name = "home_scene"
    description = (
        "Run a scene at home by name: Leaving (lights and TV off, the vacuum starts), Good "
        "night, Movie, or one the owner made. home_status lists them."
    )
    parameters = [{"name": "name", "type": "string", "required": True,
                   "description": "The scene's name."}]

    def work(self, args: dict[str, Any]) -> Any:
        result = service.run_scene(_text(args, "name"))
        rows = result["results"]
        if rows and not any(row["ok"] for row in rows):
            raise HomeError(f"{rows[0]['name']}: {rows[0]['error']}", rows[0]["hint"])
        return {"scene": result["scene"],
                "done": [f"{row['name']}: {row['detail']}" for row in rows if row["ok"]],
                "failed": [{"name": row["name"], "error": row["error"], "hint": row["hint"]}
                           for row in rows if not row["ok"]]}


class HomeSpeakTool(_HomeTool):
    name = "home_speak"
    description = "Say a short sentence out loud on the speakers at home (all of them, or a room's)."
    parameters = [
        {"name": "text", "type": "string", "required": True, "description": "What to say."},
        {"name": "room", "type": "string", "required": False, "description": "Only this room."},
    ]

    def work(self, args: dict[str, Any]) -> Any:
        result = service.speak(_text(args, "text"), room=_text(args, "room"))
        if not result["delivered"]:
            missed = result["skipped"][0]
            raise HomeError(f"nothing was said: {missed['error']}", missed.get("hint", ""))
        return {"said_on": [row["detail"] for row in result["delivered"]],
                "failed": [row["error"] for row in result["skipped"]]}


class HomeApplianceTool(_HomeTool):
    name = "home_appliance"
    description = (
        "Start, pause or stop a washer, dryer or dishwasher at home. The owner is asked first. "
        "Starting needs Remote Start switched on at the machine."
    )
    #: Water and heat in a home that may be empty: always asked.
    safety = "dangerous"
    parameters = [
        {"name": "device", "type": "string", "required": True, "description": "Its name."},
        {"name": "do", "type": "string", "required": True, "description": "start, pause or stop."},
    ]

    def work(self, args: dict[str, Any]) -> Any:
        do = _text(args, "do").lower()
        if do not in service.CYCLE:
            raise HomeError(f"unknown action {do!r}", "start, pause or stop")
        device = inventory.resolve(_text(args, "device"), inventory.load())
        if device.kind not in service.APPLIANCES:
            raise HomeError(f"{device.name} is not a washer, dryer or dishwasher",
                            "use home_control")
        service.act(device, do, asked=True)
        return {"done": f"{device.name}: {do}"}


TOOLS = (HomeStatusTool, HomeControlTool, HomeSceneTool, HomeSpeakTool, HomeApplianceTool)


def register_home_tools() -> None:
    """Register the tools under the ``home`` toolset. They are offered once a device exists."""
    from navig.agent.agent_tool_registry import get_agent_tool_registry  # noqa: PLC0415

    registry = get_agent_tool_registry()
    for tool in TOOLS:
        registry.register(tool(), toolset="home", check_fn=_has_devices)


def _has_devices() -> bool:
    try:
        return bool(inventory.load())
    except HomeError:
        return True  # an unreadable list must be reported, not hidden
