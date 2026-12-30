"""navig-tasks — project-scoped tasks, automations and the review loop.

The package is deliberately import-light: the CLI, the gateway routes and the
Telegram cards all lazy-import core so a partial NAVIG install still answers
``--help`` and reports what is missing instead of crashing at import time.
"""

from __future__ import annotations

__version__ = "0.1.2"

__all__ = ["__version__"]
