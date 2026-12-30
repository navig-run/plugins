"""navig plugin entry point — the free, toggleable ``ahk`` module.

Imported at navig gateway boot, so nothing here may import the command module (typer, the
AHK adapter, the AI generator): register() only touches the module registry.
"""

from __future__ import annotations

import logging
import sys

_log = logging.getLogger(__name__)
_REGISTERED = False


def _ahk_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="ahk",
        label="AutoHotkey",
        description="Drive Windows with AutoHotkey v2: click, type, open, windows and AI-written scripts.",
        kind=ModuleKind.APP,
        category="automation",
        icon="cursor",
        capability=None,  # free
        surfaces=["cli:ahk"],
        default_enabled=True,
        source="plugin",
        app_category="Automation",
    )


def register() -> None:
    """Idempotently register the ``ahk`` module (called by the plugin host).

    AHK is Windows-only; registering the tile on another OS would advertise a verb that
    cannot exist there (core registers `navig ahk` only on win32), so it is skipped.
    """
    global _REGISTERED
    if _REGISTERED:
        return
    if sys.platform != "win32":
        _REGISTERED = True
        return
    try:
        from navig.modules.registry import register_module

        register_module(_ahk_module_def())
    except Exception as exc:  # noqa: BLE001 — never break boot for a catalog tile
        _log.debug("navig-ahk: module registry unavailable (%s)", exc)
    _REGISTERED = True
