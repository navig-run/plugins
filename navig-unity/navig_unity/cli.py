"""Standalone entry point for the `navig-unity` console script."""

from __future__ import annotations

from navig_sdk.cli import run

from navig_unity.commands.unity import app


def main() -> None:
    run(app, "navig-unity")


if __name__ == "__main__":
    main()
