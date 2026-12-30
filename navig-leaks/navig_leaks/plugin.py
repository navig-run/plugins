"""navig-leaks plugin entry point.

Mirrors the other first-party plugins (navig-antivirus / navig-github / navig-explore):

  * **CLI** — `leaks` registers through the `navig.commands` entry-point group
    (pyproject.toml) → `navig leaks <cmd>`.
  * **Module catalog** — registers a FREE, toggleable `leaks` ModuleDef so the
    Store/deck/os surfaces show it with a health badge.

The module is a launcher, not a deck app: it has no route of its own to break, and
`navig leaks` works whether or not the gateway ever boots. Every capability is free.
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _leaks_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="leaks",
        label="Leaks",
        description="Encrypted breach intelligence: local corpus, keyed exposure checks, "
        "redacted reports. Offline — no network in the ingest, search or check path.",
        kind=ModuleKind.LAUNCHER,
        category="security",
        icon="unlock",
        capability=None,  # free
        surfaces=["cli:leaks"],
        default_enabled=True,
        source="plugin",
    )


def register() -> None:
    """Idempotently register the `leaks` module. Called by core's
    `load_entry_point_plugins()` at gateway boot; failure never blocks boot or the CLI
    (the `navig leaks` verb mounts independently)."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_leaks_module_def())
    except Exception as exc:  # pragma: no cover — best-effort, never blocks boot
        _log.warning("navig-leaks: module registry unavailable (%s)", exc)
    _REGISTERED = True
