"""navig-lights plugin entry point: registers the app tile."""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _lights_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="lights",
        label="Lights",
        description="Control your lamps — Govee over LAN or cloud, anything Home Assistant knows.",
        kind=ModuleKind.APP,
        category="life",
        icon="bulb",
        capability=None,
        surfaces=["cli:lights"],
        default_enabled=True,
        source="plugin",
    )


def register() -> None:
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_lights_module_def())
    except Exception as exc:  # pragma: no cover
        _log.warning("navig-lights: module registry unavailable (%s)", exc)
    _REGISTERED = True
