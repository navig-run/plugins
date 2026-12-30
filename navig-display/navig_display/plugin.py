"""navig-display plugin entry point — the free, toggleable ``display`` module.

Imported at navig gateway boot, so nothing here may import the command module (typer)
or open a DDC handle: ``register()`` only touches the module registry and the two chat
seams, both lazily.
"""

from __future__ import annotations

import logging

from . import ddc

_log = logging.getLogger(__name__)
_REGISTERED = False


def _display_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="display",
        label="Displays",
        description="Monitor brightness — dim, brighten, set and restore physical backlights.",
        kind=ModuleKind.APP,
        category="system",
        icon="monitor",
        capability=None,  # free — toggled via the module registry
        # It is a local-hardware verb, so there is no OS app tile: the CLI, the chat
        # surface and the agent skill are the whole capability.
        surfaces=["cli:display"],
        requires=[],
        default_enabled=True,
        source="plugin",
        app_category="Systems",
    )


def register() -> None:
    """Idempotently wire the ``display`` module and its chat seams (gateway boot)."""
    global _REGISTERED
    if _REGISTERED:
        return
    _REGISTERED = True
    if not ddc.platform_supported():
        # The verb still exists (`navig display` explains why it cannot work); advertising
        # a module tile for a capability this OS cannot run would be a lie.
        _log.info("navig-display: %s", ddc.unsupported_reason())
        return

    try:
        from navig.modules.registry import register_module

        register_module(_display_module_def())
    except Exception as exc:  # noqa: BLE001 — never break boot for a catalog tile
        _log.warning("navig-display: module registry unavailable (%s)", exc)

    _register_chat()


def _core_has_message_hook() -> bool:
    """Whether this core actually fires ``telegram:message`` (the seam ships with it)."""
    try:
        import navig.gateway.channels.plugin_text_intents  # noqa: F401

        return True
    except ImportError:
        return False


def _register_chat() -> None:
    """Own the phrases in chat (`telegram:message`) and answer button presses (`disp:`)."""
    try:
        from navig_display import telegram

        from navig.core.hooks import register_hook

        if _core_has_message_hook():
            register_hook("telegram:message", telegram.handle_message)
            _log.info("navig-display: Telegram natural-language intent registered")
        else:
            # Registering a hook nothing fires would be a comforting lie. The bundled
            # skill still routes these phrases through the agent on this core.
            _log.info(
                "navig-display: this navig has no telegram:message seam — "
                "chat is routed through the bundled skill"
            )
    except ImportError:
        _log.info(
            "navig-display: this navig has no hook bus — "
            "the bundled skill still routes chat requests through the agent"
        )

    try:
        from navig_display.telegram import PREFIX, handle_callback

        from navig.telegram.plugin_callbacks import register_callback_prefix

        register_callback_prefix(PREFIX, handle_callback, module="display")
    except ImportError:
        _log.info("navig-display: this navig has no plugin Telegram buttons — presets disabled")
