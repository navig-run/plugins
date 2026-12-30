"""navig-alexa plugin entry point: registers the app tile."""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _alexa_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="alexa",
        label="Alexa",
        description=(
            "The official Alexa Custom Skill: run NAVIG by voice, with Amazon request "
            "verification, the interaction model and the tunnel runbook. Optional "
            "Alexa Media Player integration: device list, announcements and routines."
        ),
        kind=ModuleKind.APP,
        category="operate",
        icon="mic",
        capability=None,  # free
        surfaces=["cli:alexa"],
        default_enabled=True,
        source="plugin",
    )


def register() -> None:
    """Idempotently register the ``alexa`` module (called by core's plugin host)."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_alexa_module_def())
    except Exception as exc:  # pragma: no cover - registry unavailable standalone
        _log.warning("navig-alexa: module registry unavailable (%s)", exc)
    _REGISTERED = True
