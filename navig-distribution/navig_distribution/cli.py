"""Standalone entry point for ``navig-distribution``."""

from __future__ import annotations


def main() -> int:
    from .commands.distribution import main as _main

    return _main()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
