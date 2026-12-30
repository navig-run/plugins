"""Standalone entry point for the ``navig-exif`` console script.

Installs and runs without navig — it simply invokes the same ``exif_app`` Typer app
that navig mounts as ``navig exif``. One command surface, two front doors.
"""
from __future__ import annotations

import sys

from navig_exif.commands.exif import exif_app


def _ensure_utf8_stdio() -> None:
    """Make the console able to print this CLI's own help text.

    Same trap navig-dedupe documents: on a legacy Windows console (cp1251, cp866…)
    rich cannot encode the emoji in the help and click raises UnicodeEncodeError
    while rendering ``--help``. Best-effort: a detached/non-console stream is left
    alone rather than taking the CLI down for a cosmetic concern.
    """
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def main() -> None:
    _ensure_utf8_stdio()
    exif_app()


if __name__ == "__main__":
    main()
