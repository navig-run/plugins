"""navig-sessions plugin entry point: registers the app tile."""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _sessions_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="sessions",
        label="Sessions",
        description="Read and finish the Claude Code sessions open in VS Code over CDP.",
        kind=ModuleKind.APP,
        category="devops",
        icon="terminal",
        capability=None,
        surfaces=["cli:sessions"],
        default_enabled=True,
        source="plugin",
    )


def register() -> None:
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_sessions_module_def())
    except Exception as exc:  # pragma: no cover
        _log.warning("navig-sessions: module registry unavailable (%s)", exc)
    _REGISTERED = True
