"""navig plugin entry point — the free, toggleable ``matrix`` module.

Imported at navig gateway boot, so nothing here may import the CLI module (typer, the
Matrix client, vault access): register() only touches the module registry.
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _matrix_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="matrix",
        label="Matrix",
        description="Rooms, invites, tokens, admin and the inbox bridge for the Matrix network.",
        kind=ModuleKind.APP,
        category="comms",
        icon="message",
        capability=None,  # free
        surfaces=["cli:matrix"],
        default_enabled=True,
        source="plugin",
        app_category="Comms",
    )


def register() -> None:
    """Idempotently register the ``matrix`` module (called by the plugin host)."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_matrix_module_def())
    except Exception as exc:  # noqa: BLE001 — never break boot for a catalog tile
        _log.debug("navig-matrix: module registry unavailable (%s)", exc)
    _REGISTERED = True
