"""Standalone entry point for the `navig-alice` console script."""

from __future__ import annotations

from navig_sdk.cli import run

from navig_alice.commands.alice import app


def main() -> None:
    run(app, "navig-alice")


if __name__ == "__main__":
    main()
