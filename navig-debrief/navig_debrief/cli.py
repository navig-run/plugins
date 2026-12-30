"""Standalone entry point for the ``navig-debrief`` console script.

Same Typer app navig mounts as ``navig debrief`` — one command surface, two front
doors (the navig-devnet convention).
"""

from __future__ import annotations

from navig_debrief.commands.debrief import debrief_app


def main() -> None:
    debrief_app(prog_name="navig-debrief")


if __name__ == "__main__":
    main()
