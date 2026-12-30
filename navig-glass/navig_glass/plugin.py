"""navig-glass plugin entry point.

Wires the **Glass** module into a running NAVIG daemon (mirrors
``navig-agentctl``):

  * **CLI** — ``navig glass`` registers via the ``navig.commands``
    entry-point (pyproject.toml), discovered by ``navig.cli.registration``.
  * **Deck routes** — ``/api/deck/glass/*`` register via core's
    ``gateway:register_routes`` hook, fired after
    ``load_entry_point_plugins()`` imports this module at gateway boot.
  * **Module catalog** — the FREE, toggleable ``glass`` ModuleDef
    (``cli:glass``). Switching it off 403s the routes; the standalone viewer
    never notices, because it never talked to NAVIG in the first place.

No ``os-tile`` is declared on purpose: a tile needs an in-tree webui
component, and the honest surface set for this integration is CLI + route
until one exists (declaring it would ship the "is docking" stub).
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _glass_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="glass",
        label="Glass",
        description="Instant file viewer — open files from NAVIG, same binary standalone.",
        kind=ModuleKind.APP,
        category="tools",
        icon="eye",
        capability=None,  # free — toggled via the module registry, not a license
        surfaces=["cli:glass"],
        requires=[],
        default_enabled=True,
        source="plugin",
        app_category="Tools",
        about=[
            "NAVIG Glass opens images, PDFs, video and audio in about 20 ms — "
            "a small native viewer that works with NAVIG uninstalled, and works "
            "better with it: any NAVIG surface can hand a file straight to it.",
            "Integration is discovery and launch only: no socket in the viewer, "
            "no NAVIG secret on disk, no always-online anything. The authenticated "
            "hop stays inside NAVIG's own deck routes.",
        ],
        features=[
            "navig glass open <file> — the same executable a double-click runs",
            "navig glass status — verified discovery via the --navig-info contract",
            "POST /api/deck/glass/open — authenticated launch for OS, Deck and bots",
        ],
    )


def register() -> None:
    """Idempotently register the ``glass`` module + the gateway route hook.

    Called by core's ``load_entry_point_plugins()`` at gateway boot.
    """
    global _REGISTERED
    if _REGISTERED:
        return

    try:
        from navig.modules.registry import register_module

        register_module(_glass_module_def())
    except Exception as exc:  # noqa: BLE001 — pragma: no cover
        _log.warning("navig-glass: module registry unavailable (%s)", exc)

    try:
        from navig.core.hooks import register_hook
    except Exception as exc:  # noqa: BLE001 — pragma: no cover — core too old
        _log.warning("navig-glass: hook bus unavailable (%s)", exc)
        return

    register_hook("gateway:register_routes", _register_deck_routes)
    _REGISTERED = True
    _log.info("navig-glass: deck route hook + glass module registered")


def _register_deck_routes(event) -> None:
    """Handler for ``gateway:register_routes`` — mounts the Glass routes."""
    app = (getattr(event, "context", None) or {}).get("app")
    if app is None:
        return
    from navig_glass import deck_routes

    deck_routes.register(app)
    _log.debug("navig-glass: deck routes mounted")
