"""The Home app's API on the NAVIG gateway. Every path below sits under ``/api/deck/home``.

    GET  devices         every device, and what the finder saw (asks no device)
    GET  state?id=       how one device is now
    POST action          {id, do, values?, asked?}
    POST device          {id, name, room}
    POST device/remove   {id}
    GET  scenes          POST scenes/run {name} · scenes/save {label, steps, name?} · scenes/remove {name}
    GET  connect         every brand and whether it is connected
    POST connect         {brand, values}
    POST connect/forget  {brand}
    POST scan            look for devices now
    POST finder          {on}: keep looking in the background
    POST chat            {tool, args, asked?}: run one of the chat tools, for a chat in NAVIG OS

The gateway signs people in; these routes then answer only the owner's own machines (this
one, or one linked to it), not everyone the gateway admits. Each answers 403 while the
``home`` module is off.
Devices are slow, so all the work runs in a thread.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from navig_home import accounts, finder, inventory, scenes, service
from navig_home.errors import HomeError, NotFound, UsageError

_log = logging.getLogger(__name__)


def _reply(body: dict[str, Any], status: int = 200) -> Any:
    from aiohttp import web  # noqa: PLC0415 - only a gateway has it

    return web.json_response(body, status=status)


def _route(work: Callable[[dict[str, Any]], Any]) -> Callable[[Any], Any]:
    """A handler that gives ``work`` the query or the JSON body, and answers with its result."""

    async def handler(request: Any) -> Any:
        if not request.get("deck_auth_local"):
            return _reply({"ok": False, "error": "only the owner can control the home"}, 403)
        if request.method == "GET":
            given: Any = dict(request.query)
        else:
            try:
                given = await request.json()
            except ValueError:
                given = None
            if not isinstance(given, dict):
                return _reply({"ok": False, "error": "the request must be a JSON object"}, 400)
        try:
            return _reply({"ok": True, "data": await asyncio.to_thread(work, given)})
        except HomeError as exc:
            status = 404 if isinstance(exc, NotFound) else 400 if isinstance(exc, UsageError) else 502
            return _reply({"ok": False, "error": str(exc), "hint": exc.hint}, status)
        except Exception as exc:  # noqa: BLE001 - a broken device must not break the gateway
            _log.exception("navig-home: %s failed", request.path)
            return _reply({"ok": False, "error": str(exc)}, 500)

    return handler


def _device(given: dict[str, Any]) -> inventory.Device:
    return inventory.find(str(given.get("id") or ""), inventory.load())


def _action(given: dict[str, Any]) -> dict[str, Any]:
    device, values = _device(given), given.get("values") or {}
    if not isinstance(values, dict):
        raise UsageError("values must be an object")
    service.act(device, str(given.get("do") or ""), values, asked=given.get("asked") is True)
    return service.state(device)


def _name(given: dict[str, Any]) -> dict[str, Any]:
    device = inventory.describe(str(given.get("id") or ""), name=str(given.get("name") or ""),
                                room=str(given.get("room") or ""))
    service.changed("device", id=device.id)
    return service.describe(device)


def _remove(given: dict[str, Any]) -> dict[str, Any]:
    device = inventory.remove(str(given.get("id") or ""))
    service.changed("removed", id=device.id)
    return {"id": device.id}


def _scene_save(given: dict[str, Any]) -> dict[str, Any]:
    steps = given.get("steps")
    if not isinstance(steps, list):
        raise UsageError("steps must be a list")
    scene = scenes.save_scene(str(given.get("label") or ""), steps,
                              name=str(given.get("name") or ""),
                              description=str(given.get("description") or ""))
    service.changed("scenes")
    return {"name": scene.name}


def _scene_remove(given: dict[str, Any]) -> dict[str, Any]:
    scenes.remove_scene(str(given.get("name") or ""))
    service.changed("scenes")
    return {}


def _brands(_given: dict[str, Any]) -> dict[str, Any]:
    return {"brands": accounts.overview(), "amazon": service.amazon()}


def _connect(given: dict[str, Any]) -> dict[str, Any]:
    chosen = accounts.brand(str(given.get("brand") or ""))
    raw = given.get("values") or {}
    if not isinstance(raw, dict):
        raise UsageError("values must be an object")
    values = {str(key): str(value) for key, value in raw.items() if value is not None}
    if chosen.id == "alexa":
        email = values.get("email", "").strip()
        if not email:
            raise UsageError("type the email of your Amazon account")
        return {"amazon": service.amazon_sign_in(email, values.get("domain") or "amazon.com")}
    if not chosen.fields:
        raise UsageError(f"{chosen.title} needs no account", chosen.steps)
    return service.connect(chosen.id, values)


def _forget(given: dict[str, Any]) -> dict[str, Any]:
    gone = accounts.disconnect(str(given.get("brand") or ""))
    service.changed("connected")
    return {"forgotten": gone}


def _finder(given: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(given.get("on"), bool):
        raise UsageError("on must be true or false")
    finder.switch(given["on"])
    service.changed("finder")
    return {"auto": finder.enabled()}


def _chat(given: dict[str, Any]) -> Any:
    """The tools the brain's own chat has, so "lights off" means the same in NAVIG OS."""
    from navig_home.agent_tools import HomeApplianceTool, TOOLS  # noqa: PLC0415 - needs navig

    wanted, args = str(given.get("tool") or ""), given.get("args") or {}
    tool = next((tool for tool in TOOLS if tool.name == wanted), None)
    if tool is None or not isinstance(args, dict):
        raise UsageError(f"no such tool: {wanted!r}", f"one of: {', '.join(t.name for t in TOOLS)}")
    if tool is HomeApplianceTool and given.get("asked") is not True:
        raise UsageError("starting or stopping an appliance needs a yes from the owner first")
    return tool().work(args)


GET = {
    "devices": lambda given: service.home(),
    "state": lambda given: service.state(_device(given)),
    "scenes": lambda given: {"scenes": service.scene_list()},
    "connect": _brands,
}
POST = {
    "action": _action,
    "device": _name,
    "device/remove": _remove,
    "scenes/run": lambda given: service.run_scene(str(given.get("name") or ""),
                                                  asked=given.get("asked") is True),
    "scenes/save": _scene_save,
    "scenes/remove": _scene_remove,
    "connect": _connect,
    "connect/forget": _forget,
    "scan": lambda given: {"started": service.look()},
    "finder": _finder,
    "chat": _chat,
}


def register(app: Any) -> None:
    """Mount the API, each route closed while the ``home`` module is off."""
    from navig.modules.gate import requires_module  # noqa: PLC0415 - only a gateway mounts it

    gate = requires_module("home")
    for path, work in GET.items():
        app.router.add_get(f"/api/deck/home/{path}", gate(_route(work)))
    for path, work in POST.items():
        app.router.add_post(f"/api/deck/home/{path}", gate(_route(work)))
    gateway = app.get("gateway")
    if gateway is not None:
        _tell_windows(gateway)


def _tell_windows(gateway: Any) -> None:
    """Send ``home_update`` to open windows whenever the home changed, from any thread."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # windows still refresh by themselves every minute

    def tell(event: dict[str, Any]) -> None:
        queue = getattr(gateway, "system_events", None)
        if queue is not None and not loop.is_closed():
            asyncio.run_coroutine_threadsafe(queue.emit("home_update", event), loop)

    service.add_listener(tell)
