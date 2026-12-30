"""Standalone entry point for the `navig-tv` console script."""

from __future__ import annotations

from navig_sdk.cli import run

from navig_tv.commands.tv import app


def main() -> None:
    run(app, "navig-tv")


if __name__ == "__main__":
    main()
