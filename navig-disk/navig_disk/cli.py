"""Standalone entry point for the ``navig-disk`` console script."""
from __future__ import annotations

import sys

from navig_disk.commands.disk import disk_app


def _ensure_utf8_stdio() -> None:
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def main() -> None:
    _ensure_utf8_stdio()
    disk_app()


if __name__ == "__main__":
    main()
