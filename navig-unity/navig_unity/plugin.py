"""navig-unity plugin entry point: registers the app tile."""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _unity_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="unity",
        label="Unity",
        description="Build, deploy and verify a Unity Android / Meta Quest project: toolchain, tests, APK, headset smoke test.",
        kind=ModuleKind.APP,
        category="build",
        icon="box",
        capability=None,
        surfaces=["cli:unity"],
        default_enabled=True,
        source="plugin",
    )


def register() -> None:
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_unity_module_def())
    except Exception as exc:  # pragma: no cover
        _log.warning("navig-unity: module registry unavailable (%s)", exc)
    _REGISTERED = True
