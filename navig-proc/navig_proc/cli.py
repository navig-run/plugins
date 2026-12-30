"""Standalone entry point for the ``navig-proc`` console script."""
from __future__ import annotations

import sys

from navig_proc.commands.proc import proc_app


def _ensure_utf8_stdio() -> None:
    """Legacy Windows consoles cannot encode the help text's emoji; best-effort fix."""
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def main() -> None:
    _ensure_utf8_stdio()
    proc_app()


if __name__ == "__main__":
    main()
