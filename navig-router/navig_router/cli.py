"""Standalone ``navig-router`` script (the ``navig router`` group is the real door)."""

from __future__ import annotations

from .commands.router import router_app


def main() -> None:
    router_app()
