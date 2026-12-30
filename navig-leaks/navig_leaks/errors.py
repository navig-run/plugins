"""Exceptions. Every one of these is a *closed* failure: the caller prints, then exits non-zero.

The exit-code contract (docs/plugin-spec.md § CLI): a command that PRINTS a failure must
EXIT non-zero. `typer.Exit` derives from RuntimeError, so any broad `except Exception`
must re-raise it first — `shields_exit` below is the one place that rule is written down.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator


class LeaksError(Exception):
    """Base class. `exit_code` is what the CLI turns this into."""

    exit_code = 1


class UsageError(LeaksError):
    """Bad argument, missing config, nothing to do. The user has to change the command."""

    exit_code = 2


class ContainerError(LeaksError):
    """The encrypted container could not be opened, created or written."""


class LockedError(LeaksError):
    """An operation needs the container open, and it is not."""


class KdfError(LeaksError):
    """Key derivation refused: unusable passphrase, unsupported KDF, bad key material."""


class IntegrityError(LeaksError):
    """A check failed. Never downgraded to a warning: fail closed."""


class UnsafePath(LeaksError):
    """Refused destination (web root, device path, symlinked traversal, reserved name)."""


class LimitExceeded(LeaksError):
    """A hard resource limit was hit (member size, archive depth, entries, ratio)."""


class ArchiveError(LeaksError):
    """An archive could not be read safely."""


class ParseError(LeaksError):
    """A record could not be parsed. Callers count these; they do not abort a batch."""


class QueryError(UsageError):
    """The query text is malformed or exceeds the query budget."""


@contextmanager
def shields_exit() -> Iterator[None]:
    """Re-raise `typer.Exit` past a broad handler.

    `except Exception` catches `typer.Exit` (it derives from RuntimeError), turning a
    deliberate exit into `Error: 1` at exit 0. Wrap every broad handler in this.
    """
    import typer  # noqa: PLC0415

    try:
        yield
    except typer.Exit:
        raise
