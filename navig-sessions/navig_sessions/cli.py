"""Standalone entry point for the `navig-sessions` console script."""

from __future__ import annotations

from navig_sdk.cli import run

from navig_sessions.commands.sessions import app


def main() -> None:
    run(app, "navig-sessions")


if __name__ == "__main__":
    main()
