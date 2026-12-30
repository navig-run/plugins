"""Standalone entry point for the `navig-leaks` console script.

Installs and runs without navig: the same `leaks_app` that navig mounts as `navig leaks`.
One command surface, two front doors.
"""

from __future__ import annotations

from navig_sdk.cli import run

from navig_leaks.commands.leaks import leaks_app


def main() -> None:
    run(leaks_app, "navig-leaks")


if __name__ == "__main__":
    main()
