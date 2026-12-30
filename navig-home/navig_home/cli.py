"""Standalone entry point for the `navig-home` console script."""

from __future__ import annotations

from navig_sdk.cli import run

from navig_home.commands.home import app


def main() -> None:
    run(app, "navig-home")


if __name__ == "__main__":
    main()
