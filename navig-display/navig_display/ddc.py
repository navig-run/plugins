"""The public brightness engine: platform gate + thin wrappers over the backend.

Everything above this module (CLI, chat, skill) talks to these four functions, so a
future Linux (``ddcutil``) backend is one import swap and no caller changes.
"""

from __future__ import annotations

import sys

from .model import Monitor


class DisplayError(RuntimeError):
    """Brightness cannot be read or written on this machine, or for these panels."""


def platform_supported() -> bool:
    return sys.platform == "win32"


def unsupported_reason() -> str:
    if platform_supported():
        return ""
    return (
        "Display brightness is implemented for Windows (DDC/CI) only — "
        f"this machine is {sys.platform}. On Linux, `ddcutil` does the same job."
    )


def read_monitors() -> list[Monitor]:
    """Every connected panel with its current brightness; empty when none answer."""
    if not platform_supported():
        raise DisplayError(unsupported_reason())
    from . import _win32

    return _win32.list_monitors()


def write_levels(levels: dict[str, int]) -> dict[str, str]:
    """Apply ``{monitor.device: percent}``; returns ``{device: error}`` for failures."""
    if not platform_supported():
        raise DisplayError(unsupported_reason())
    from . import _win32

    return _win32.set_levels(levels)
