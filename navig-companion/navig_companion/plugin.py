"""navig-companion plugin entry point — register the free "companion" module."""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="companion",
        label="Companion",
        description="A voice companion for NAVIG — speak thoughts/briefings, read notifications, run quizzes.",
        kind=ModuleKind.APP,
        category="grow",
        icon="waveform",
        capability=None,  # free
        surfaces=["cli:companion"],
        default_enabled=True,
        source="plugin",
    )


def register() -> None:
    """Idempotently register the ``companion`` module (core loads plugins once)."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_module_def())
    except Exception as exc:  # pragma: no cover - registry unavailable
        _log.warning("navig-companion: module registry unavailable (%s)", exc)
    _REGISTERED = True
