"""navig-debrief plugin entry point.

Registers:

* **CLI** — ``debrief`` via the ``navig.commands`` entry point (``navig debrief``).
* **Module catalog** — a free, toggleable ``debrief`` ModuleDef, so per-space
  activation gates the verb, the tile and the agent tool together.
* **Deck routes** — ``/api/deck/debrief/*`` (list · inspect · build) mounted on the
  ``gateway:register_routes`` hook; local requests only.
* **Agent tool** — ``debrief_build`` (toolset ``debrief``): the agent can turn the
  session it just worked through into a report without shelling out.

Every import of navig is inside :func:`register`, so importing this module (or the
whole package) never requires navig to be installed.
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _debrief_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="debrief",
        label="Debrief",
        description=(
            "Turn a finished work session into a visual presentation: a slide deck "
            "from transcript facts (navig debrief), plus the scrolling HTML report "
            "with timeline, files and PNG shots."
        ),
        kind=ModuleKind.APP,
        category="build",
        icon="clapperboard",
        capability=None,  # free
        surfaces=["cli:debrief", "toolset:debrief", "os-tile:debrief"],
        requires=[],
        default_enabled=True,
        app_category="Knowledge",
        about=[
            "A debrief is facts plus story: every number comes from the session "
            "transcript, and the prose/diagrams come from a small story.json — the "
            "default output is a slide presentation you can show, not a log.",
            "The technical report stays one command away (navig debrief build): "
            "navigable HTML with deep links, search and PNG section shots.",
        ],
        features=[
            "navig debrief — the slide presentation of the last session",
            'navig debrief --plan "…" — present a proposal before it is built',
            "navig debrief build last --shots — the full technical report + PNGs",
            "navig debrief list — sessions available on this computer",
            "--profile board · --export pdf · --technical evidence appendix",
            "Debrief tile in NAVIG OS — deck/report preview, build either",
            "Deterministic facts: tool calls, files, commands, deliveries, durations",
        ],
        source="plugin",
    )


def register() -> None:
    """Idempotently register the ``debrief`` module, routes hook and agent tool."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_debrief_module_def())
    except Exception as exc:  # pragma: no cover — module registry absent (standalone CLI)
        _log.warning("navig-debrief: module registry unavailable (%s)", exc)
    try:
        from navig_debrief.agent_tools import register_debrief_tools

        register_debrief_tools()
    except Exception as exc:  # noqa: BLE001 — never block boot
        _log.warning("navig-debrief: agent tool not registered (%s)", exc)
    try:
        from navig.core.hooks import register_hook

        register_hook("gateway:register_routes", _register_deck_routes)
    except Exception as exc:  # noqa: BLE001 — a CLI process has no gateway; harmless
        _log.debug("navig-debrief: gateway hook not registered (%s)", exc)
    _REGISTERED = True


def _register_deck_routes(event) -> None:
    """Handler for ``gateway:register_routes`` — mounts the Debrief deck API."""
    app = (getattr(event, "context", None) or {}).get("app")
    if app is None:
        return
    try:
        from navig_debrief.deck_routes import register

        register(app)
        _log.debug("navig-debrief: deck API routes mounted")
    except Exception as exc:  # noqa: BLE001 — never break the gateway boot
        _log.warning("navig-debrief: could not mount deck routes (%s)", exc)
