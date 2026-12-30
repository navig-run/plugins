"""Resolve which Space a share command works in.

Order: ``--space`` (a Space name, or a path) → the active Space (the canonical
``resolve_active_space()`` reader) → the nearest directory above the invocation cwd that
holds a ``.navig/``. Core's resolvers are used when navig is installed; standalone, only
the path/upward rules apply — the shim mirrors ``_typed_path.py`` so the plugin keeps its
"runs without navig" contract.
"""

from __future__ import annotations

import os
from pathlib import Path

from navig_notes._typed_path import resolve_user_path


def _core_resolvers():
    """(resolve_active_space, resolve_space) when core is installed, else (None, None)."""
    try:
        from navig.commands.space import resolve_active_space
        from navig.spaces.resolver import resolve_space
    except Exception:  # noqa: BLE001 — standalone: no core to ask
        return None, None
    return resolve_active_space, resolve_space


def _path_like(value: str) -> bool:
    return "/" in value or "\\" in value or value.endswith(".navig") or value in (".", "..")


def space_root(space: str | None = None) -> Path:
    """The Space's root folder (the directory whose ``.navig`` holds its files).

    Raises ``ValueError`` with a message meant for the terminal (exit code 2 in the CLI).
    """
    active, resolve_space = _core_resolvers()

    if space:
        if resolve_space is not None and not _path_like(space):
            try:
                cfg = resolve_space(space, None)
                path = getattr(cfg, "path", None)
                if path is not None and Path(path).exists():
                    return Path(path)
            except Exception:  # noqa: BLE001 — not a known Space name → try it as a path
                pass
        candidate = resolve_user_path(space)
        if candidate.exists() or _path_like(space):
            return candidate
        raise ValueError(
            f"No Space named {space!r} and no such path. Pass a path to a Space folder, "
            f"or run inside a Space (navig space switch)."
        )

    if active is not None and resolve_space is not None:
        name = active()
        if name:
            try:
                cfg = resolve_space(name, None)
                path = getattr(cfg, "path", None)
                if path is not None and Path(path).exists():
                    return Path(path)
            except Exception:  # noqa: BLE001 — fall through to the upward walk
                pass

    # The global CONFIG dir is not a Space: walking up from anywhere under the user's
    # home would otherwise return ~/.navig itself (and write ~/.navig/.navig/notes).
    excluded: set[Path] = {Path.home().resolve()}
    try:
        from navig.config import get_config_manager

        cfg_dir = get_config_manager().global_config_dir
        if cfg_dir:
            excluded.add(Path(cfg_dir).resolve())
    except Exception:  # noqa: BLE001 — standalone: home is the only exclusion
        pass
    start = Path(os.environ.get("NAVIG_INVOCATION_CWD") or os.getcwd())
    for cand in (start, *start.parents):
        nav = cand / ".navig"
        if nav.is_dir() and nav.resolve() not in excluded:
            return cand
    raise ValueError(
        "No Space here — pass --space <name or path> (or run inside a Space folder)."
    )


def notes_dir(root: Path) -> Path:
    """Where the shared notes live: ``<root>/.navig/notes``."""
    return Path(root) / ".navig" / "notes"


__all__ = ["notes_dir", "space_root"]
