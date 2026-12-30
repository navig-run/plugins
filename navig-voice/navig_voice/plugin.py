"""navig-voice plugin entry point: registers the ``assistant`` module tile.

The package is ``navig-voice`` and the config namespace stays ``plugins.voice.*``,
but the module id and the mounted command are ``assistant``: NAVIG core already
owns the ``voice`` module and the ``navig voice`` command, so the plugin must not
collide with either.
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _assistant_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="assistant",
        label="Assistant",
        description=(
            "A local voice stack: wake word and speech-to-text when the [audio] extra is "
            "installed, a rules NLU with skills, local TTS, and an OpenAI-compatible "
            "endpoint that makes NAVIG the brain behind Home Assistant Assist."
        ),
        kind=ModuleKind.APP,
        category="operate",
        icon="mic",
        capability=None,  # free
        surfaces=["cli:assistant"],
        default_enabled=True,
        source="plugin",
    )


def register() -> None:
    """Idempotently register the ``assistant`` module (called by core's plugin host)."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_assistant_module_def())
    except Exception as exc:  # pragma: no cover - registry unavailable standalone
        _log.warning("navig-voice: module registry unavailable (%s)", exc)
    try:
        from navig.core.hooks import register_hook

        register_hook("gateway:register_routes", _register_deck_routes)
    except Exception as exc:  # noqa: BLE001 - an older core has no hook bus
        _log.debug("navig-voice: speaker settings page unavailable (%s)", exc)
    _REGISTERED = True


def _register_deck_routes(event) -> None:
    """Mount the speaker settings routes when a gateway starts."""
    app = (getattr(event, "context", None) or {}).get("app")
    if app is None:
        return
    from navig_voice import deck_routes

    deck_routes.register(app)
