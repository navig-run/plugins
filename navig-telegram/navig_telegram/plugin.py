"""navig plugin entry point — the free, toggleable ``telegram`` module.

Imported at navig gateway boot, so nothing here may import the command module (typer, the
MTProto stack): register() only touches the module registry.
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _telegram_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="telegram",
        label="Telegram",
        description="Bot management, sessions, status and the MTProto user-account surface.",
        kind=ModuleKind.APP,
        category="comms",
        icon="send",
        capability=None,  # free
        # discover() applies plugin defs OVER built-ins for the same id — a total
        # replace, not a merge (the registry WARNs when fields drop). So this entry
        # must carry every field the module had as a builtin: only cli: here after
        # the 2026-10-18 move dropped the OS tile and the deck section from the live
        # catalog (and turned tests/gateway/test_deck_http_routes red on every gate),
        # and requires=["gateway"] was the field the registry WARN named.
        surfaces=["cli:telegram", "os-tile:telegram", "deck-section:telegram"],
        requires=["gateway"],
        default_enabled=True,
        source="plugin",
        app_category="Comms",
    )


def register() -> None:
    """Idempotently register the ``telegram`` module (called by the plugin host)."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_telegram_module_def())
    except Exception as exc:  # noqa: BLE001 — never break boot for a catalog tile
        _log.debug("navig-telegram: module registry unavailable (%s)", exc)
    _REGISTERED = True
