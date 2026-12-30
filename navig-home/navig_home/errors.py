"""navig-home errors — one exception family carrying an actionable hint and an exit code.

The exit codes follow the NAVIG plugin contract: a command that prints a failure must
not exit 0. ``UsageError`` (exit 2) covers "you asked for something that cannot be
resolved": an unknown device id, an invalid argument, a provider that is not configured.
``HomeError`` (exit 1) covers an operation that was attempted and failed.
"""

from __future__ import annotations


class HomeError(RuntimeError):
    """A navig-home failure with a hint the operator can act on."""

    exit_code = 1

    def __init__(self, message: str, hint: str = "", *, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.hint = hint
        if exit_code is not None:
            self.exit_code = exit_code


class UsageError(HomeError):
    """Bad input or an unresolvable target — exit 2."""

    exit_code = 2


class NotConfigured(UsageError):
    """A provider or path has no credentials yet — a configuration gap, not a failure."""

    exit_code = 2


class NotFound(UsageError):
    """A device or scene name did not resolve."""

    exit_code = 2


class InventoryError(HomeError):
    """The inventory (or a requested change to it) is unusable."""


class SceneError(HomeError):
    """A scene definition is unreadable or a step failed."""


class PersonaError(HomeError):
    """The persona file is unreadable."""
