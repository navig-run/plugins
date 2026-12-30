"""Standalone entry point for the ``navig-voice`` console script."""

from __future__ import annotations

from navig_sdk.cli import run

from navig_voice.commands.voice import app


def main() -> None:
    run(app, "navig-voice")


if __name__ == "__main__":
    main()
