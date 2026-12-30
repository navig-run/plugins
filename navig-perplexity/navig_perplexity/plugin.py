"""navig-perplexity plugin entry point.

Registers the ``perplexity`` module so the app appears in navig's module registry (and its
``cli:perplexity`` surface is enabled by default). The CLI itself is mounted by the
``navig.commands`` entry point in ``pyproject.toml``, not from here.
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _perplexity_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="perplexity",
        label="Perplexity",
        description="Ask the Perplexity desktop app over CDP — researched answers without spending agent tokens.",
        kind=ModuleKind.APP,
        category="grow",
        icon="search",
        capability=None,  # free: it drives the operator's own app
        surfaces=["cli:perplexity"],
        default_enabled=True,
        source="plugin",
    )


def register() -> None:
    """Idempotently register the ``perplexity`` module."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_perplexity_module_def())
    except Exception as exc:  # pragma: no cover - registry is optional when standalone
        _log.warning("navig-perplexity: module registry unavailable (%s)", exc)
    _REGISTERED = True
