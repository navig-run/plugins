"""Standalone entry point for the `navig-alexa` console script."""

from __future__ import annotations

from navig_sdk.cli import run

from navig_alexa.commands.alexa import app


def main() -> None:
    run(app, "navig-alexa")


if __name__ == "__main__":
    main()
