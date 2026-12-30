"""navig-home plugin entry point: the Home app, its API, the chat tools and the finder."""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _home_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="home",
        label="Home",
        description="One control plane for the whole home — lights, switches, vacuum, "
                    "climate, humidifier, purifier, washer/dryer/dishwasher, wake-up light, "
                    "projector, router/DHCP truth, scenes and speech.",
        kind=ModuleKind.APP,
        category="life",
        icon="house",
        capability=None,
        surfaces=["cli:home", "toolset:home", "os-tile:home"],
        requires=["gateway"],
        default_enabled=True,
        source="plugin",
        app_category="Life",
        scope="brain",
    )


def register() -> None:
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_home_module_def())
    except Exception as exc:  # pragma: no cover
        _log.warning("navig-home: module registry unavailable (%s)", exc)
    _register_finder()
    try:
        from navig_home.agent_tools import register_home_tools

        register_home_tools()
    except Exception as exc:  # noqa: BLE001 - never block boot
        _log.warning("navig-home: chat tools not registered (%s)", exc)
    try:
        from navig.core.hooks import register_hook

        register_hook("gateway:register_routes", _register_deck_routes)
    except Exception as exc:  # noqa: BLE001 - never block boot
        _log.warning("navig-home: gateway route hook not registered (%s)", exc)
    _REGISTERED = True


def _register_deck_routes(event) -> None:
    """Mount ``/api/deck/home/*`` when the gateway starts."""
    app = (getattr(event, "context", None) or {}).get("app")
    if app is None:
        return
    try:
        from navig_home import deck_routes

        deck_routes.register(app)
    except Exception as exc:  # noqa: BLE001 - the gateway must start without the Home app
        _log.warning("navig-home: could not mount the Home API (%s)", exc)


def _register_finder() -> None:
    """Let the daemon's one background loop call the device finder."""
    try:
        from navig.agent.proactive.engine import register_watcher
    except ImportError:
        _log.info("navig-home: this navig has no watcher seam — devices are found by hand only")
        return
    register_watcher("home", _tick, has_work=_has_work)


def _has_work() -> bool:
    from navig_home import finder

    return _module_on() and finder.enabled()


def _module_on() -> bool:
    try:
        from navig.modules.registry import get_registry

        return bool(get_registry().is_enabled("home"))
    except Exception:  # noqa: BLE001 - an unreadable module state is "off"
        return False


async def _tick() -> None:
    if not _module_on():
        return
    from navig_home import finder

    await finder.tick()
