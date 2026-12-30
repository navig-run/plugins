"""navig-disk plugin entry point — a FREE, toggleable ``disk`` ModuleDef.

Kept light: imported at gateway boot, so it must not pull psutil or run PowerShell.
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _disk_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="disk",
        label="Disk",
        description="Plain-language drive health: disks, volumes, free space and SMART (wear, temperature, errors).",
        kind=ModuleKind.APP,
        category="tools",
        icon="hard-drive",
        capability=None,  # free
        surfaces=["cli:disk"],
        default_enabled=True,
        source="plugin",
        app_category="Systems",
    )


def register() -> None:
    """Idempotently register the ``disk`` module. Called by core's
    ``load_entry_point_plugins()``."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_disk_module_def())
    except Exception as exc:  # pragma: no cover
        _log.warning("navig-disk: module registry unavailable (%s)", exc)
    _REGISTERED = True
