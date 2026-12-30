"""navig-alice plugin entry point: registers the app tile."""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _alice_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="alice",
        label="Alice",
        description=(
            "A Yandex Dialog (навык Алисы) webhook served by NAVIG, plus Yandex Station "
            "and smart-home control through api.iot.yandex.net."
        ),
        kind=ModuleKind.APP,
        category="operate",
        icon="mic",
        capability=None,  # free
        surfaces=["cli:alice"],
        default_enabled=True,
        source="plugin",
    )


def register() -> None:
    """Idempotently register the ``alice`` module (called by core's plugin host)."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_alice_module_def())
    except Exception as exc:  # pragma: no cover - registry unavailable standalone
        _log.warning("navig-alice: module registry unavailable (%s)", exc)
    _REGISTERED = True
