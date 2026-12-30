"""Standalone entry point for the ``navig-perplexity`` console script.

Installs and runs without navig: the same ``perplexity`` app navig mounts as
``navig perplexity``. One command surface, two front doors.
"""

from __future__ import annotations

from navig_sdk.cli import run

from navig_perplexity.commands.perplexity import app


def main() -> None:
    run(app, "navig-perplexity")


if __name__ == "__main__":
    main()
