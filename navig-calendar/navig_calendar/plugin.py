"""navig-calendar plugin entry point.

Wires the Calendar into a running NAVIG brain (the navig-email shape):

  * **CLI** — ``navig calendar`` registers through the ``navig.commands`` entry point.
  * **Module catalog** — a FREE, toggleable ``calendar`` module with a desktop tile.
  * **Deck routes** — ``/api/deck/calendar/*`` mount through core's
    ``gateway:register_routes`` hook; each route checks the module switch.
  * **Telegram** — ``/today`` ``/tomorrow`` ``/week`` ``/month`` ``/next`` ``/calendar``, the
    ``cal:`` buttons and the free-text reply hook, all through core's plugin seams and the
    one bot that already exists.
  * **Watcher** — registers :func:`navig_calendar.watcher.tick` with the proactive engine,
    which is the single owner of when calendar messages go out.

Nothing here runs when navig is absent: standalone, the package is the ICS reader and the
``navig-calendar`` command, and this module is never imported.
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False

MODULE_ID = "calendar"


def _calendar_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id=MODULE_ID,
        label="Calendar",
        description="Your year as an agenda — import, plan, and an agent that prepares ahead.",
        kind=ModuleKind.APP,
        category="grow",
        icon="calendar",
        capability=None,  # free
        surfaces=["os-tile:calendar", "cli:calendar"],
        requires=["gateway"],
        default_enabled=True,
        source="plugin",
        app_category="Life",
        about=[
            "Bring a year of work and personal plans into one agenda: import ICS files, "
            "preview exactly what will change, and keep your progress when you re-import.",
            "The same agenda is in Telegram. An opt-in agent sends a morning briefing, "
            "prepares ahead, and adapts when plans slip — within quiet hours and a daily limit.",
        ],
        features=[
            "Today, Week, Month and Year views across any number of calendars",
            "ICS import with preview, de-duplication and undo",
            "Done / Started / Blocked / Move / Snooze from the OS or Telegram",
            "Off · Reminders · Coach · Coach + Research, with quiet hours and a daily cap",
        ],
    )


def register() -> None:
    """Idempotently register the ``calendar`` module and its brain-side wiring. Called by
    core's ``load_entry_point_plugins()`` at gateway boot."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_calendar_module_def())
    except Exception as exc:  # pragma: no cover
        _log.warning("navig-calendar: module registry unavailable (%s)", exc)

    try:
        from navig.core.hooks import register_hook
    except Exception as exc:  # pragma: no cover - core too old / partial install
        _log.warning("navig-calendar: hook bus unavailable (%s)", exc)
        _REGISTERED = True
        return

    register_hook("gateway:register_routes", _register_deck_routes)
    _register_telegram(register_hook)
    _register_watcher()
    _REGISTERED = True
    _log.info("navig-calendar: calendar module, routes hook, Telegram surface and watcher registered")


def _register_deck_routes(event) -> None:
    """Handler for ``gateway:register_routes`` — mounts the routes and binds the live brain
    (its event queue for live refresh, its Telegram channel for private delivery)."""
    app = (getattr(event, "context", None) or {}).get("app")
    if app is None:
        return
    from navig_calendar import agenda, deck_routes, outbound, watcher

    deck_routes.register(app)
    gateway = None
    try:
        gateway = app.get("gateway")
    except Exception:  # noqa: BLE001 - no gateway object: routes still serve, delivery stays off
        gateway = None
    if gateway is not None:
        outbound.bind_gateway(gateway)
        watcher.set_delivery(outbound.BrainDelivery())
        agenda.add_listener(_live_refresh(gateway))
    _log.debug("navig-calendar: deck routes mounted")


def _live_refresh(gateway):
    """A listener that tells open clients the calendar changed (``calendar_update``)."""
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    def emit(kind: str, payload: dict) -> None:
        if loop is None or loop.is_closed():
            return
        queue = getattr(gateway, "system_events", None)
        if queue is not None:
            data = {"kind": kind, **{k: v for k, v in payload.items() if k != "principal"}}
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(queue.emit("calendar_update", data)))
        # An entry changed somewhere other than Telegram: redraw the cards that mention it,
        # so the chat stops offering "Done" on something already done in the OS.
        if kind == "occurrence" and payload.get("surface") not in ("telegram", "system", "coach"):
            channel = (getattr(gateway, "channels", None) or {}).get("telegram")
            principal, key = payload.get("principal"), payload.get("key")
            if channel is not None and principal and key:
                from navig_calendar import tg

                loop.call_soon_threadsafe(
                    lambda: asyncio.ensure_future(tg.refresh_cards(channel, principal, key))
                )

    return emit


def _register_telegram(register_hook) -> None:
    from navig_calendar import tg

    try:
        from navig.telegram.plugin_callbacks import register_callback_prefix

        register_callback_prefix(tg.PREFIX, tg.handle, module=MODULE_ID)
    except ImportError:
        _log.info("navig-calendar: this navig has no plugin Telegram buttons — cards are not sent")
        return
    except ValueError as exc:
        _log.warning("navig-calendar: the cal: prefix was refused (%s)", exc)
        return
    try:
        from navig.telegram.plugin_commands import register
    except ImportError:
        _log.info("navig-calendar: this navig has no plugin command seam — no /today in chat")
    else:
        for name, handler, description in (
            ("today", tg.cmd_today, "Today's agenda"),
            ("tomorrow", tg.cmd_tomorrow, "Tomorrow's agenda"),
            ("week", tg.cmd_week, "The next seven days"),
            ("month", tg.cmd_month, "The rest of this month"),
            ("next", tg.cmd_next, "What is coming up next"),
            ("calendar", tg.cmd_calendar, "Calendar: pause, resume, progress, status"),
        ):
            register(name, handler, description=description, usage=f"/{name}", plugin=MODULE_ID)
    register_hook("telegram:message", tg.on_message)


def _register_watcher() -> None:
    """Hand the proactive engine the calendar's tick. A core without the seam keeps serving
    the agenda — it just sends nothing, and the Calendar's health view says so."""
    try:
        from navig.agent.proactive.engine import register_watcher
    except ImportError:
        _log.info("navig-calendar: this navig has no proactive watcher seam — no calendar messages")
        return
    register_watcher(MODULE_ID, _tick, has_work=_has_work)


def _module_on() -> bool:
    try:
        from navig.modules.registry import get_registry

        return bool(get_registry().is_enabled(MODULE_ID))
    except Exception:  # noqa: BLE001 - an unreadable module state is "off"
        return False


def _has_work() -> bool:
    from navig_calendar import agenda

    return _module_on() and agenda.has_calendars()


async def _tick() -> None:
    """The engine's once-a-minute call. Off means off: a disabled module sends nothing."""
    if not _module_on():
        return
    from navig_calendar import watcher

    await watcher.tick()
