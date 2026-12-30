"""navig-exif plugin entry point.

Mirrors the minimal exemplar (navig-dedupe): a CLI verb via the ``navig.commands``
entry-point group and a FREE, toggleable ``exif`` ModuleDef so the Store / deck / os
surfaces show it. No gateway routes.

Kept light — this module is imported at navig gateway boot, so it must NOT pull
Pillow/pypdf (those load lazily inside the engine when a scan actually runs).
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _exif_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="exif",
        label="Exif",
        description="View, edit, copy, export & erase photo and document metadata (GPS, device, author) — local-only.",
        kind=ModuleKind.APP,
        category="tools",
        icon="image",
        capability=None,  # free
        surfaces=["cli:exif"],
        default_enabled=True,
        source="plugin",
        app_category="Privacy",
    )


def register() -> None:
    """Idempotently register the ``exif`` module. Called by core's
    ``load_entry_point_plugins()``."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_exif_module_def())
    except Exception as exc:  # pragma: no cover
        _log.warning("navig-exif: module registry unavailable (%s)", exc)
    _REGISTERED = True
