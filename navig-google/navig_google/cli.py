"""Standalone entry point for the `navig-google` console script."""

from __future__ import annotations

from navig_sdk.cli import run

from navig_google.commands.google import app


def main() -> None:
    run(app, "navig-google")


if __name__ == "__main__":
    main()
