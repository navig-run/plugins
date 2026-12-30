"""navig-proc plugin entry point — a FREE, toggleable ``proc`` ModuleDef.

Kept light: imported at gateway boot, so it must not pull psutil/pywin32.
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _proc_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="proc",
        label="Proc",
        description="Processes, ports, startup and live file/registry/network events — the operator's machine monitor.",
        kind=ModuleKind.APP,
        category="tools",
        icon="activity",
        capability=None,  # free
        surfaces=["cli:proc"],
        default_enabled=True,
        source="plugin",
        app_category="Systems",
    )


def register() -> None:
    """Idempotently register the ``proc`` module. Called by core's
    ``load_entry_point_plugins()``."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_proc_module_def())
    except Exception as exc:  # pragma: no cover
        _log.warning("navig-proc: module registry unavailable (%s)", exc)
    _REGISTERED = True
