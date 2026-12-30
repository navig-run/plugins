"""Standalone entry point for the `navig-lights` console script."""

from __future__ import annotations

from navig_sdk.cli import run

from navig_lights.commands.lights import app


def main() -> None:
    run(app, "navig-lights")


if __name__ == "__main__":
    main()
