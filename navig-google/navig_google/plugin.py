"""navig-google plugin entry point: registers the app tile with navig's module registry."""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _google_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="google",
        label="Google AI Search",
        description="AI answers grounded in Google Search through the Gemini API — cited, billed, sanctioned.",
        kind=ModuleKind.APP,
        category="grow",
        icon="search",
        capability=None,  # the operator's own Google API key
        surfaces=["cli:google"],
        default_enabled=True,
        source="plugin",
    )


def register() -> None:
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_google_module_def())
    except Exception as exc:  # pragma: no cover - registry is optional when standalone
        _log.warning("navig-google: module registry unavailable (%s)", exc)
    _REGISTERED = True
