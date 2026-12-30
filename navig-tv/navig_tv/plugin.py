"""navig-tv plugin entry point: registers the app tile."""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _tv_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="tv",
        label="TV",
        description="Full control of a Fire TV / Android TV over ADB: power, d-pad, apps, text, volume, screenshots.",
        kind=ModuleKind.APP,
        category="media",
        icon="tv",
        capability=None,
        surfaces=["cli:tv"],
        default_enabled=True,
        source="plugin",
    )


def register() -> None:
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_tv_module_def())
    except Exception as exc:  # pragma: no cover
        _log.warning("navig-tv: module registry unavailable (%s)", exc)
    _REGISTERED = True
